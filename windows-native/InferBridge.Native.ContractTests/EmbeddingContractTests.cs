using System.Text.Json;

namespace InferBridge.Native;

internal static class EmbeddingContractTests
{
    public static void Run()
    {
        static EmbeddingOutcome Parse(string json)
        {
            using var doc = JsonDocument.Parse(json);
            return EmbeddingPlayground.Parse(doc.RootElement, "embed", 3);
        }
        const string valid = """
            {"model":"embed","usage":{"prompt_tokens":9},"data":[
              {"index":2,"embedding":[-1e300,0]},
              {"index":0,"embedding":[1e-300,0]},
              {"index":1,"embedding":[0,2]}]}
            """;
        var result = Parse(valid);
        if (result.Dimensions != 2 || result.Tokens != 9
            || !result.Similarities.SequenceEqual(new double[] { 1, 0, -1 }))
            throw new InvalidOperationException("Embedding response order or cosine incorrect.");
        foreach (string bad in new[] {
            valid.Replace("\"index\":2", "\"index\":0"),
            valid.Replace("\"embed\"", "\"other\""),
            valid.Replace("[0,2]", "[0,0]"),
            valid.Replace("[0,2]", "[2]"),
            valid.Replace("[0,2]", "[0,1e999]"),
            valid.Replace("\"prompt_tokens\":9", "\"prompt_tokens\":-1"),
        })
        {
            try { Parse(bad); }
            catch (JsonException) { continue; }
            throw new InvalidOperationException("Malformed embedding response accepted.");
        }
        if (!EmbeddingPlayground.SplitTexts(" a\r\n\r b\nc ").SequenceEqual(new[] { "a", "b", "c" }))
            throw new InvalidOperationException("Embedding input line parsing failed.");
        try { EmbeddingPlayground.Validate(Enumerable.Repeat("text", 9).ToArray()); }
        catch (ArgumentException) { return; }
        throw new InvalidOperationException("Oversized embedding batch accepted.");
    }
}
