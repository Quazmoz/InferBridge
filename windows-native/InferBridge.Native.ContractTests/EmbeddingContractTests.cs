using System.Net;
using System.Text;
using System.Text.Json;

namespace InferBridge.Native;

internal static class EmbeddingContractTests
{
    private sealed class Handler(Func<HttpRequestMessage, CancellationToken, Task<HttpResponseMessage>> respond)
        : HttpMessageHandler
    {
        protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken token)
            => respond(request, token);
    }

    private static HttpResponseMessage Json(string body, HttpStatusCode status = HttpStatusCode.OK)
        => new(status) { Content = new StringContent(body, Encoding.UTF8, "application/json") };

    public static async Task RunAsync(string root)
    {
        Run();
        const int port = 19480;
        const string owner = "embedding-panel-owner-123456";
        const string key = "embedding-key";
        const string engineId = "0123456789abcdef0123456789abcdef";
        string metadata = Path.Combine(root, "embedding-instance.json");
        File.WriteAllText(metadata, JsonSerializer.Serialize(new { nonce = owner, port }));
        string nonce = owner;
        int posts = 0;
        bool restartAfterPost = false;
        using var client = new BackendClient(new Handler(async (request, token) =>
        {
            string path = request.RequestUri!.AbsolutePath;
            if (path == "/desktop/instance")
                return Json(JsonSerializer.Serialize(new { instance_nonce = nonce, port }));
            if (path is "/health/live" or "/health/ready") return Json("""{"status":"ok"}""");
            if (request.Headers.Authorization?.Parameter != key)
                return Json("""{"detail":"unauthorized"}""", HttpStatusCode.Unauthorized);
            if (path == "/v1/models") return Json("""{"data":[]}""");
            if (path == "/v1/models/slots")
                return Json("""{"slots":[{"role":"embedding","model":"embed","device":"CPU","status":"loaded","engine_id":"0123456789abcdef0123456789abcdef"}]}""");
            if (path != "/v1/embeddings" || request.Method != HttpMethod.Post)
                throw new InvalidOperationException("Unexpected embedding route " + path);
            posts++;
            using var doc = JsonDocument.Parse(await request.Content!.ReadAsStringAsync(token));
            var body = doc.RootElement;
            if (body.GetProperty("model").GetString() != "embed"
                || body.GetProperty("encoding_format").GetString() != "float"
                || body.GetProperty("input").GetArrayLength() != 2
                || body.GetProperty("inferbridge_engine_id").GetString() != engineId)
                throw new InvalidOperationException("Unexpected embedding request.");
            if (restartAfterPost)
            {
                nonce = "embedding-restarted-owner-1234";
                File.WriteAllText(metadata, JsonSerializer.Serialize(new { nonce, port }));
            }
            return Json("""{"model":"embed","usage":{"prompt_tokens":2},"data":[{"index":0,"embedding":[1,0]},{"index":1,"embedding":[0,1]}]}""");
        }), metadata);
        var slot = await client.GetEmbeddingSlotAsync(key, CancellationToken.None, owner);
        if (slot is not { ModelId: "embed", Device: "CPU", EngineId: engineId })
            throw new InvalidOperationException("Resident embedding slot not resolved.");
        var result = await client.EmbedAsync("embed", ["one", "two"], key, CancellationToken.None, owner, engineId);
        if (posts != 1 || !result.Similarities.SequenceEqual(new double[] { 1, 0 }))
            throw new InvalidOperationException("Embedding HTTP contract failed.");
        restartAfterPost = true;
        try
        {
            await client.EmbedAsync("embed", ["one", "two"], key, CancellationToken.None, owner, engineId);
            throw new InvalidOperationException("Restarted engine result accepted.");
        }
        catch (IOException) { }
        try
        {
            await client.EmbedAsync("embed", ["one", "two"], key, CancellationToken.None, owner, engineId);
            throw new InvalidOperationException("Stale session authorized a request.");
        }
        catch (IOException) { }
        if (posts != 2) throw new InvalidOperationException("Stale session reached inference or retried.");
    }

    private static void Run()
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
        if (!result.Matrix[0].SequenceEqual(new double[] { 1, 0, -1 })
            || !result.Matrix[1].SequenceEqual(new double[] { 0, 1, 0 })
            || !result.Matrix[2].SequenceEqual(new double[] { -1, 0, 1 })
            || !result.Ranking.SequenceEqual(new[] { 1, 2 }))
            throw new InvalidOperationException("Pairwise cosine matrix or ranking incorrect.");
        var tie = Parse(valid.Replace("[-1e300,0]", "[0,2]"));
        if (!tie.Ranking.SequenceEqual(new[] { 1, 2 }))
            throw new InvalidOperationException("Equal scores did not retain input order.");
        var reordered = Parse(valid.Replace("[1e-300,0]", "[-1,0]"));
        if (!reordered.Ranking.SequenceEqual(new[] { 2, 1 }))
            throw new InvalidOperationException("Query ranking did not sort descending.");
        using (var single = JsonDocument.Parse("""{"model":"embed","usage":{"prompt_tokens":1},"data":[{"index":0,"embedding":[2,3]}]}"""))
        {
            var one = EmbeddingPlayground.Parse(single.RootElement, "embed", 1);
            if (one.Ranking.Count != 0 || one.Matrix.Count != 1 || one.Matrix[0][0] != 1)
                throw new InvalidOperationException("Single-vector matrix or ranking incorrect.");
        }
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
