using System.Diagnostics;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;

namespace InferBridge.Native;

public sealed partial class MainWindow
{
    private bool _embeddingBusy;
    private int _embeddingEpoch;

    private void InvalidateEmbeddingPanel()
    {
        _embeddingEpoch++;
        EmbeddingResults.Children.Clear();
        EmbeddingStatus.Text = "Refresh the connection, then run the embedding check.";
        UpdateEmbeddingButtons();
    }

    private void UpdateEmbeddingButtons()
    {
        if (EmbeddingRunButton is null || EmbeddingTextBox is null) return;
        EmbeddingRunButton.IsEnabled = _hubMetadata is not null && !_hubBusy && !_embeddingBusy
            && !_quitting && !_closing.IsCancellationRequested;
        EmbeddingTextBox.IsEnabled = !_embeddingBusy;
        EmbeddingProgress.IsActive = _embeddingBusy;
    }

    private void EmbeddingTextBox_TextChanged(object sender, TextChangedEventArgs args)
    {
        if (EmbeddingResults is null || EmbeddingStatus is null || _embeddingBusy) return;
        EmbeddingResults.Children.Clear();
        EmbeddingStatus.Text = "Input changed. Run a new embedding check.";
    }

    private async void EmbeddingRunButton_Click(object sender, RoutedEventArgs args)
    {
        if (_hubMetadata is not { } metadata || _hubBusy || _embeddingBusy || _quitting
            || _closing.IsCancellationRequested) return;
        string[] texts = EmbeddingPlayground.SplitTexts(EmbeddingTextBox.Text);
        string key = ApiKeyBox.Password;
        int epoch = _embeddingEpoch;
        _embeddingBusy = true;
        UpdateEmbeddingButtons();
        EmbeddingResults.Children.Clear();
        EmbeddingStatus.Text = "Checking the resident embedding model…";
        try
        {
            EmbeddingPlayground.Validate(texts);
            ModelSlot? slot = await _backend.GetEmbeddingSlotAsync(key, _closing.Token, metadata.SessionNonce);
            if (epoch != _embeddingEpoch || _closing.IsCancellationRequested) return;
            if (key != ApiKeyBox.Password)
            {
                EmbeddingStatus.Text = "API key changed. Run a new check.";
                return;
            }
            if (slot?.ModelId is not string model || slot.EngineId is not string engineId)
            {
                EmbeddingStatus.Text = "No verified embedding model loaded. Load an embedding model or update the local engine.";
                return;
            }
            EmbeddingStatus.Text = "Running local embedding inference…";
            var timer = Stopwatch.StartNew();
            var result = await _backend.EmbedAsync(model, texts, key, _closing.Token, metadata.SessionNonce, engineId);
            timer.Stop();
            var current = await _backend.GetEmbeddingSlotAsync(key, _closing.Token, metadata.SessionNonce);
            if (epoch != _embeddingEpoch || _closing.IsCancellationRequested) return;
            if (key != ApiKeyBox.Password)
            {
                EmbeddingStatus.Text = "API key changed. Run a new check.";
                return;
            }
            if (current is null || current.ModelId != model || current.Device != slot.Device || current.EngineId != engineId)
            {
                EmbeddingStatus.Text = "The embedding slot changed. Run a new check.";
                return;
            }
            EmbeddingResults.Children.Add(Ui.Text("Query: line 1 · " + texts[0]));
            if (result.Ranking.Count > 0)
                EmbeddingResults.Children.Add(Ui.Text("Documents ranked by cosine similarity"));
            foreach (int i in result.Ranking)
            {
                var line = Ui.Text(EmbeddingPlayground.Describe(i, result.Similarities[i], texts[i]));
                line.IsTextSelectionEnabled = true;
                EmbeddingResults.Children.Add(line);
            }
            EmbeddingResults.Children.Add(Ui.Text("Pairwise cosine similarity (input line numbers)"));
            for (int i = 0; i < result.Matrix.Count; i++)
            {
                string scores = string.Join(" · ", result.Matrix[i].Select((score, j) =>
                    (j + 1) + ": " + score.ToString("0.000", System.Globalization.CultureInfo.InvariantCulture)));
                var row = Ui.Text("Line " + (i + 1) + " → " + scores);
                row.IsTextSelectionEnabled = true;
                EmbeddingResults.Children.Add(row);
            }
            EmbeddingStatus.Text = model + " · " + result.Dimensions + " dimensions · "
                + result.Tokens + " input tokens · " + timer.ElapsedMilliseconds + " ms client round trip.";
        }
        catch (Exception) when (_closing.IsCancellationRequested) { }
        catch (Exception error)
        {
            if (epoch == _embeddingEpoch)
                EmbeddingStatus.Text = key != ApiKeyBox.Password ? "API key changed. Run a new check."
                    : "Embedding check failed: " + SafeError(error);
        }
        finally
        {
            _embeddingBusy = false;
            if (!_closing.IsCancellationRequested) UpdateEmbeddingButtons();
        }
    }
}
