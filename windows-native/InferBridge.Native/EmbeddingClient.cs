using System.Globalization;
using System.Text.Json;

namespace InferBridge.Native;

internal sealed record EmbeddingOutcome(int Dimensions, int Tokens, IReadOnlyList<double> Similarities,
    IReadOnlyList<double[]> Matrix, IReadOnlyList<int> Ranking);

internal static class EmbeddingPlayground
{
    public const int MaximumTexts = 8;
    public const int MaximumChars = 12000;
    public const int MaximumDimensions = 4096;

    public static string[] SplitTexts(string text) =>
        text.Split(new[] { '\r', '\n' }, StringSplitOptions.RemoveEmptyEntries)
            .Select(line => line.Trim()).Where(line => line.Length > 0).ToArray();

    public static void Validate(IReadOnlyList<string> texts)
    {
        if (texts.Count is < 1 or > MaximumTexts
            || texts.Any(string.IsNullOrWhiteSpace)
            || texts.Sum(text => (long)text.Length) > MaximumChars)
            throw new ArgumentException("Enter 1–8 nonempty lines, up to 12,000 characters total.");
    }

    public static EmbeddingOutcome Parse(JsonElement root, string model, int count)
    {
        if (count is < 1 or > MaximumTexts || root.ValueKind != JsonValueKind.Object
            || !root.TryGetProperty("model", out var name) || name.ValueKind != JsonValueKind.String
            || name.GetString() != model || !root.TryGetProperty("data", out var rows)
            || rows.ValueKind != JsonValueKind.Array || rows.GetArrayLength() != count
            || !root.TryGetProperty("usage", out var usage) || usage.ValueKind != JsonValueKind.Object
            || !usage.TryGetProperty("prompt_tokens", out var tokens) || tokens.ValueKind != JsonValueKind.Number
            || !tokens.TryGetInt32(out int tokenCount) || tokenCount < 0)
            throw new JsonException("Invalid embedding response.");

        var vectors = new double[count][];
        int dimensions = 0;
        foreach (var row in rows.EnumerateArray())
        {
            if (row.ValueKind != JsonValueKind.Object || !row.TryGetProperty("index", out var index)
                || index.ValueKind != JsonValueKind.Number || !index.TryGetInt32(out int position)
                || position < 0 || position >= count || vectors[position] is not null
                || !row.TryGetProperty("embedding", out var vector) || vector.ValueKind != JsonValueKind.Array
                || vector.GetArrayLength() is < 1 or > MaximumDimensions
                || (dimensions != 0 && vector.GetArrayLength() != dimensions))
                throw new JsonException("Invalid embedding vector or index.");
            dimensions = vector.GetArrayLength();
            var values = new double[dimensions];
            int i = 0;
            foreach (var value in vector.EnumerateArray())
            {
                if (value.ValueKind != JsonValueKind.Number || !value.TryGetDouble(out double number)
                    || !double.IsFinite(number))
                    throw new JsonException("Invalid embedding coordinate.");
                values[i++] = number;
            }
            double scale = values.Max(value => Math.Abs(value));
            if (scale == 0) throw new JsonException("A zero vector has no cosine similarity.");
            for (i = 0; i < values.Length; i++) values[i] /= scale;
            double norm = Math.Sqrt(values.Sum(value => value * value));
            for (i = 0; i < values.Length; i++) values[i] /= norm;
            vectors[position] = values;
        }
        var matrix = new double[count][];
        for (int row = 0; row < count; row++)
        {
            matrix[row] = new double[count];
            matrix[row][row] = 1;
            for (int column = 0; column < row; column++)
            {
                double score = Math.Clamp(vectors[row].Zip(vectors[column], (a, b) => a * b).Sum(), -1, 1);
                matrix[row][column] = matrix[column][row] = score;
            }
        }
        var ranking = Enumerable.Range(1, count - 1).OrderByDescending(i => matrix[0][i])
            .ThenBy(i => i).ToArray();
        return new EmbeddingOutcome(dimensions, tokenCount, matrix[0], matrix, ranking);
    }

    public static string Describe(int index, double similarity, string text) =>
        (index + 1) + ". " + similarity.ToString("0.000", CultureInfo.InvariantCulture) + " · " + text;
}

internal sealed partial class BackendClient
{
    public async Task<ModelSlot?> GetEmbeddingSlotAsync(string? apiKey, CancellationToken cancellationToken,
        string expectedSessionNonce)
    {
        string origin = await RequireVerifiedOriginAsync(apiKey, cancellationToken, expectedSessionNonce);
        using var document = await GetJsonAsync(origin + "/v1/models/slots", apiKey,
            cancellationToken, TimeSpan.FromSeconds(6));
        return ModelSlot.Parse(document.RootElement)
            .FirstOrDefault(slot => slot.Role == "embedding" && slot.Resident && slot.Status == "loaded"
                && slot.EngineId is not null);
    }

    public async Task<EmbeddingOutcome> EmbedAsync(string model, IReadOnlyList<string> texts,
        string? apiKey, CancellationToken cancellationToken, string expectedSessionNonce, string engineId)
    {
        EmbeddingPlayground.Validate(texts);
        if (engineId.Length != 32 || !engineId.All(ch => ch is >= '0' and <= '9' or >= 'a' and <= 'f'))
            throw new ArgumentException("Invalid embedding engine identity.", nameof(engineId));
        if (string.IsNullOrWhiteSpace(model) || model.Length > 512 || model.Any(char.IsControl))
            throw new ArgumentException("Invalid embedding model.", nameof(model));
        string origin = await RequireVerifiedOriginAsync(apiKey, cancellationToken, expectedSessionNonce);
        using var reply = await PostJsonAsync(origin + "/v1/embeddings", JsonSerializer.Serialize(new
        {
            model, input = texts, encoding_format = "float", inferbridge_engine_id = engineId,
        }), apiKey, cancellationToken, TimeSpan.FromSeconds(120), MaximumChatBytes);
        var result = EmbeddingPlayground.Parse(reply.RootElement, model, texts.Count);
        await RequireVerifiedOriginAsync(apiKey, cancellationToken, expectedSessionNonce);
        return result;
    }
}
