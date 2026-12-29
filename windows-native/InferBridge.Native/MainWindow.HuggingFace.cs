using System.Diagnostics;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;

namespace InferBridge.Native;

// Native controls only: all network, credentials and inference remain in the engine.
public sealed partial class MainWindow
{
    private bool _hfBusy;
    private bool _hfLoaded;
    private bool _hfSearching;
    private bool _hfPreparing;
    private HuggingFaceAccount? _hfAccount;

    private void UpdateHuggingFaceButtons()
    {
        bool idle = !_hfBusy && !_hfPreparing && !_quitting && !_closing.IsCancellationRequested;
        bool authorized = _engineConnected && _rejectedApiKey is null;
        HfRefreshButton.IsEnabled = idle;
        HfConnectButton.IsEnabled = idle && authorized;
        HfTestButton.IsEnabled = idle && authorized && _hfAccount?.Configured == true;
        HfRemoveButton.IsEnabled = idle && authorized && _hfAccount?.Removable == true;
        HfSearchButton.IsEnabled = idle && !_hfSearching && authorized;
    }

    private void ShowHuggingFaceStatus(HuggingFaceAccount account)
    {
        _hfAccount = account;
        _hfLoaded = true;
        bool connected = account.Configured && account.State == "connected";
        HfAccountText.Text = account.Configured
            ? "Account: " + (account.Username.Length > 0 ? account.Username : "Not verified")
                + "\nVerification: " + account.State.Replace('_', ' ')
                + "\nCredential source: " + (account.Source == "secure_store"
                    ? "InferBridge secure store" : "Environment configuration")
            : "No Hugging Face account token configured.";
        HfInfo.Severity = connected ? InfoBarSeverity.Success
            : account.Configured ? InfoBarSeverity.Warning : InfoBarSeverity.Informational;
        HfInfo.Message = connected ? "Account verified by the engine."
            : account.Configured
                ? "Credential requires verification. Use Test access to check it."
                : "Add a read-scoped user token to access restricted models.";
        UpdateHuggingFaceButtons();
    }

    private static string SafeHuggingFaceError(Exception error) => error switch
    {
        HuggingFaceCredentialException => error.Message,
        ArgumentException => "Use a valid local model ID and name, supported device, and compatible token budgets.",
        EngineRequestException => error.Message,
        _ => SafeError(error),
    };

    private async Task RefreshHuggingFaceAsync()
    {
        if (_hfBusy || _quitting || _closing.IsCancellationRequested) return;
        _hfBusy = true;
        UpdateHuggingFaceButtons();
        HfProgress.IsActive = true;
        try
        {
            ShowHuggingFaceStatus(await _backend.GetHuggingFaceAccountAsync(
                ApiKeyBox.Password, _closing.Token));
        }
        catch (Exception) when (_closing.IsCancellationRequested) { }
        catch (Exception error) when (!_closing.IsCancellationRequested)
        {
            _hfLoaded = false;
            _hfAccount = null;
            HfAccountText.Text = "Account status unavailable.";
            HfInfo.Severity = InfoBarSeverity.Warning;
            HfInfo.Message = SafeHuggingFaceError(error);
        }
        finally
        {
            _hfBusy = false;
            HfProgress.IsActive = false;
            if (!_closing.IsCancellationRequested) UpdateHuggingFaceButtons();
        }
    }

    private async Task ChangeHuggingFaceAsync(
        Func<Task<HuggingFaceAccount>> action, string success)
    {
        if (_hfBusy || _quitting || _closing.IsCancellationRequested) return;
        _hfBusy = true;
        UpdateHuggingFaceButtons();
        HfProgress.IsActive = true;
        try
        {
            var account = await action();
            if (_closing.IsCancellationRequested) return;
            ShowHuggingFaceStatus(account);
            HfInfo.Message = success;
        }
        catch (Exception) when (_closing.IsCancellationRequested) { }
        catch (Exception error) when (!_closing.IsCancellationRequested)
        {
            _hfLoaded = false; // a timeout may occur after a successful mutation
            HfInfo.Severity = InfoBarSeverity.Warning;
            HfInfo.Message = SafeHuggingFaceError(error)
                + " Refresh account status before trying again.";
        }
        finally
        {
            _hfBusy = false;
            HfProgress.IsActive = false;
            if (!_closing.IsCancellationRequested) UpdateHuggingFaceButtons();
        }
    }

    private async void HfRefreshButton_Click(object sender, RoutedEventArgs args) =>
        await RefreshHuggingFaceAsync();

    private async void HfTestButton_Click(object sender, RoutedEventArgs args)
    {
        if (_hfAccount?.Configured != true) return;
        await ChangeHuggingFaceAsync(
            () => _backend.TestHuggingFaceAccountAsync(ApiKeyBox.Password, _closing.Token),
            "Hugging Face verified the current account token.");
    }

    private async void HfConnectButton_Click(object sender, RoutedEventArgs args)
    {
        if (_hfBusy || !_engineConnected || _quitting || _closing.IsCancellationRequested)
            return;
        _hfBusy = true;
        UpdateHuggingFaceButtons();
        try
        {
            if (await PromptHuggingFaceTokenAsync() is not { } token
                || _closing.IsCancellationRequested) return;
            _hfBusy = false;
            await ChangeHuggingFaceAsync(
                () => _backend.SaveHuggingFaceTokenAsync(
                    token, ApiKeyBox.Password, _closing.Token),
                "Hugging Face token verified and stored by the local engine.");
        }
        catch (Exception) when (_closing.IsCancellationRequested) { }
        catch (Exception error) when (!_closing.IsCancellationRequested)
        {
            HfInfo.Severity = InfoBarSeverity.Warning;
            HfInfo.Message = SafeHuggingFaceError(error);
        }
        finally
        {
            _hfBusy = false;
            if (!_closing.IsCancellationRequested) UpdateHuggingFaceButtons();
        }
    }

    /// <summary>Asks for a read-scoped token; null when cancelled. The secret is never kept in the box.</summary>
    private async Task<string?> PromptHuggingFaceTokenAsync()
    {
        var secretBox = new PasswordBox
        {
            Header = "Read-scoped Hugging Face token",
            PlaceholderText = "hf_…",
            MaxLength = 503,
            Width = 340,
        };
        try
        {
            var dialog = new ContentDialog
            {
                XamlRoot = ((FrameworkElement)Content).XamlRoot,
                Title = "Connect Hugging Face",
                Content = secretBox,
                PrimaryButtonText = "Verify and save",
                CloseButtonText = "Cancel",
                DefaultButton = ContentDialogButton.Close,
            };
            return await dialog.ShowAsync() == ContentDialogResult.Primary ? secretBox.Password : null;
        }
        finally
        {
            secretBox.Password = string.Empty;
        }
    }

    /// <summary>
    /// Sends a download/conversion request; when the engine's Hugging Face preflight refuses
    /// it, shows the access dialog and repeats the request once access is confirmed (the
    /// browser replays it the same way). Cancel rethrows the refusal, so nothing is queued.
    /// </summary>
    private async Task<string> WithHuggingFaceAccessAsync(Func<Task<string>> request, string? catalogModelId)
    {
        while (true)
        {
            try
            {
                return await request();
            }
            catch (EngineRequestException refusal)
                when (refusal.HuggingFaceAccess is not null && !_closing.IsCancellationRequested)
            {
                if (!await ResolveHuggingFaceAccessAsync(refusal.HuggingFaceAccess, catalogModelId)) throw;
            }
        }
    }

    /// <summary>
    /// Native "Hugging Face access check" dialog (web: app/huggingface_access_ui.py): explains
    /// a gated, missing-token, not-found or network refusal and offers Configure token, Open
    /// model page and Check access again. True only after the engine confirms access.
    /// </summary>
    private async Task<bool> ResolveHuggingFaceAccessAsync(HuggingFaceAccessIssue issue, string? catalogModelId)
    {
        string problem = "";
        while (!_closing.IsCancellationRequested)
        {
            var (title, guidance, configure, openPage) = issue.Presentation;
            var layout = new StackPanel { Spacing = 10, MaxWidth = 460 };
            layout.Children.Add(Ui.Text(issue.Message));
            var repository = Ui.Text(issue.SourceModel.Length > 0 ? issue.SourceModel
                : catalogModelId ?? "Hugging Face model");
            repository.FontFamily = new Microsoft.UI.Xaml.Media.FontFamily("Consolas");
            repository.IsTextSelectionEnabled = true;
            layout.Children.Add(repository);
            layout.Children.Add(Ui.Text(guidance, secondary: true));
            if (openPage)
            {
                var open = new HyperlinkButton { Content = "Open model page", Tag = issue.ModelUrl };
                open.Click += HfOpenModel_Click;
                layout.Children.Add(open);
            }
            if (problem.Length > 0)
                layout.Children.Add(new InfoBar
                {
                    IsOpen = true, IsClosable = false, Severity = InfoBarSeverity.Warning, Message = problem,
                });
            var dialog = new ContentDialog
            {
                XamlRoot = ((FrameworkElement)Content).XamlRoot,
                Title = title,
                Content = layout,
                PrimaryButtonText = "Check access again",
                SecondaryButtonText = configure ? "Configure token" : "",
                CloseButtonText = "Cancel",
                DefaultButton = ContentDialogButton.Primary,
            };
            ContentDialogResult choice = await dialog.ShowAsync();
            if (choice == ContentDialogResult.None || _closing.IsCancellationRequested) return false;
            try
            {
                if (choice == ContentDialogResult.Secondary)
                {
                    if (await PromptHuggingFaceTokenAsync() is not { } token) continue;
                    ShowHuggingFaceStatus(await _backend.SaveHuggingFaceTokenAsync(
                        token, ApiKeyBox.Password, _closing.Token));
                }
                await _backend.CheckHuggingFaceAccessAsync(
                    issue, catalogModelId, ApiKeyBox.Password, _closing.Token);
                return true;
            }
            catch (Exception) when (_closing.IsCancellationRequested) { return false; }
            catch (EngineRequestException refusal) when (refusal.HuggingFaceAccess is not null)
            {
                issue = refusal.HuggingFaceAccess;
                problem = issue.Message;
            }
            catch (Exception error)
            {
                problem = SafeHuggingFaceError(error);
            }
        }
        return false;
    }

    private async void HfRemoveButton_Click(object sender, RoutedEventArgs args)
    {
        if (_hfBusy || _hfAccount?.Removable != true
            || _quitting || _closing.IsCancellationRequested) return;
        _hfBusy = true;
        UpdateHuggingFaceButtons();
        try
        {
            var confirmation = new ContentDialog
            {
                XamlRoot = ((FrameworkElement)Content).XamlRoot,
                Title = "Remove Hugging Face token?",
                Content = "Remove the Hugging Face token stored on this PC? A token set through the HF_TOKEN environment variable cannot be removed here. Downloads already in progress may continue.",
                PrimaryButtonText = "Remove token",
                CloseButtonText = "Cancel",
                DefaultButton = ContentDialogButton.Close,
            };
            if (await confirmation.ShowAsync() != ContentDialogResult.Primary
                || _closing.IsCancellationRequested) return;
            _hfBusy = false;
            await ChangeHuggingFaceAsync(
                () => _backend.RemoveHuggingFaceTokenAsync(
                    ApiKeyBox.Password, _closing.Token),
                "Stored token removed. Refresh if an environment fallback remains.");
        }
        catch (Exception) when (_closing.IsCancellationRequested) { }
        catch (Exception error) when (!_closing.IsCancellationRequested)
        {
            HfInfo.Severity = InfoBarSeverity.Warning;
            HfInfo.Message = SafeHuggingFaceError(error);
        }
        finally
        {
            _hfBusy = false;
            if (!_closing.IsCancellationRequested) UpdateHuggingFaceButtons();
        }
    }

    private async void HfSearchButton_Click(object sender, RoutedEventArgs args)
    {
        if (_hfSearching || _hfBusy || !_engineConnected
            || _quitting || _closing.IsCancellationRequested) return;
        string query = HfSearchBox.Text.Trim();
        string task = (HfTaskPicker.SelectedItem as ComboBoxItem)?.Tag as string
            ?? "text-generation";
        if (query.Length is < 1 or > 200)
        {
            HfSearchSummary.Text = "Enter a model name or repository ID.";
            return;
        }
        _hfSearching = true;
        UpdateHuggingFaceButtons();
        HfSearchSummary.Text = "Searching the Hugging Face Hub through the local engine…";
        try
        {
            IReadOnlyList<HuggingFaceModel> models = await _backend.SearchHuggingFaceAsync(
                query, task, ApiKeyBox.Password, _closing.Token);
            if (_closing.IsCancellationRequested) return;
            HfSearchResults.Children.Clear();
            foreach (HuggingFaceModel model in models)
            {
                var row = new StackPanel { Spacing = 5 };
                row.Children.Add(new TextBlock
                {
                    Text = model.Id,
                    TextWrapping = TextWrapping.Wrap,
                    FontWeight = Microsoft.UI.Text.FontWeights.SemiBold,
                    IsTextSelectionEnabled = true,
                });
                row.Children.Add(new TextBlock
                {
                    Text = model.Task + " · " + model.Backend
                        + " · " + model.Downloads.ToString("N0") + " downloads · "
                        + model.Likes.ToString("N0") + " likes",
                    TextWrapping = TextWrapping.Wrap,
                    Foreground = Ui.ResBrush("TextFillColorSecondaryBrush"),
                });
                var open = new Button
                {
                    Content = "Review model on Hugging Face",
                    HorizontalAlignment = HorizontalAlignment.Left,
                    Tag = model.ModelUrl,
                };
                open.Click += HfOpenModel_Click;
                row.Children.Add(open);
                var prepare = new Button
                {
                    Content = "Configure download",
                    HorizontalAlignment = HorizontalAlignment.Left,
                    Tag = model,
                };
                AutomationProperties.SetName(prepare, "Configure download for " + model.Id);
                prepare.Click += HfPrepareModel_Click;
                row.Children.Add(prepare);
                HfSearchResults.Children.Add(row);
            }
            HfSearchSummary.Text = models.Count == 0
                ? "No models found. Try another search."
                : models.Count + " remote candidate models. These are not verified as compatible, downloaded or loaded.";
        }
        catch (Exception) when (_closing.IsCancellationRequested) { }
        catch (Exception error) when (!_closing.IsCancellationRequested)
        {
            // Preserve existing results when a new query fails.
            HfSearchSummary.Text = "Search failed: " + SafeHuggingFaceError(error);
        }
        finally
        {
            _hfSearching = false;
            if (!_closing.IsCancellationRequested) UpdateHuggingFaceButtons();
        }
    }


    private async void HfPrepareModel_Click(object sender, RoutedEventArgs args)
    {
        if (sender is not Button { Tag: HuggingFaceModel model }
            || _hfBusy || _hfPreparing || _hfSearching || _isManaging
            || !_engineConnected || _rejectedApiKey is not null
            || _quitting || _closing.IsCancellationRequested)
            return;

        _hfPreparing = true;
        UpdateHuggingFaceButtons();
        HfProgress.IsActive = true;
        try
        {
            // Build choices from current backend discovery, not assumed GPU/NPU support.
            DeviceInventory devices = await _backend.GetDevicesAsync(
                ApiKeyBox.Password, _closing.Token);
            if (_closing.IsCancellationRequested) return;
            string[] available = new[] { "CPU", "GPU", "NPU" }.Where(target =>
                devices.Available.Any(found => found == target
                    || found.StartsWith(target + ".", StringComparison.Ordinal))).ToArray();
            if (available.Length == 0)
                throw new InvalidOperationException(
                    "The engine reported no supported inference devices. Scan hardware first.");

            var modelId = new TextBox
            {
                Header = "Local model ID",
                Text = model.SuggestedLocalId,
                MaxLength = 128,
                PlaceholderText = "Unique filesystem-safe identifier",
            };
            string suggestedName = model.Id.Split('/')[^1];
            var modelName = new TextBox
            {
                Header = "Model display name",
                Text = suggestedName[..Math.Min(160, suggestedName.Length)],
                MaxLength = 160,
            };
            var target = new ComboBox
            {
                Header = "Conversion and inference device",
                HorizontalAlignment = HorizontalAlignment.Left,
                MinWidth = 230,
            };
            foreach (string device in available)
                target.Items.Add(new ComboBoxItem { Content = device, Tag = device });
            // AUTO lets OpenVINO choose among detected devices, as in the web form.
            target.Items.Add(new ComboBoxItem { Content = "AUTO (OpenVINO selects)", Tag = "AUTO" });
            target.SelectedIndex = 0;

            var format = new ComboBox
            {
                Header = "Weight format",
                HorizontalAlignment = HorizontalAlignment.Left,
                MinWidth = 230,
            };
            foreach (string weight in new[] { "int4", "int8", "fp16" })
                format.Items.Add(new ComboBoxItem { Content = weight, Tag = weight });
            bool noTextOutput = model.Backend is "openvino-embeddings" or "openvino-rerank"
                or "openvino-image-generation";
            format.SelectedIndex = model.Backend == "openvino-image-generation" ? 2
                : noTextOutput ? 1 : 0;

            var context = new NumberBox
            {
                Header = "Max context length (128–262,144 tokens)",
                Value = noTextOutput ? 512 : 2048, Minimum = 128, Maximum = 262144,
                SmallChange = 512, SpinButtonPlacementMode = NumberBoxSpinButtonPlacementMode.Compact,
                ValidationMode = NumberBoxValidationMode.Disabled,
                HorizontalAlignment = HorizontalAlignment.Left, MinWidth = 230,
            };
            var output = new NumberBox
            {
                Header = noTextOutput ? "Max output tokens (this model type uses 0)" : "Max output tokens",
                Value = noTextOutput ? 0 : 512, Minimum = noTextOutput ? 0 : 1, Maximum = 65536,
                SmallChange = 64, IsEnabled = !noTextOutput,
                SpinButtonPlacementMode = NumberBoxSpinButtonPlacementMode.Compact,
                ValidationMode = NumberBoxValidationMode.Disabled,
                HorizontalAlignment = HorizontalAlignment.Left, MinWidth = 230,
            };
            // Same INT4 controls and defaults as the web "Granular Quantization Options".
            var groupSize = new ComboBox
            {
                Header = "INT4 group size", HorizontalAlignment = HorizontalAlignment.Left, MinWidth = 230,
            };
            groupSize.Items.Add(new ComboBoxItem { Content = "128 (standard)", Tag = 128 });
            groupSize.Items.Add(new ComboBoxItem { Content = "-1 (channel-wise / NPU optimized)", Tag = -1 });
            groupSize.SelectedIndex = 0;
            var ratio = new NumberBox
            {
                Header = "INT4 weight ratio (0–1)", Value = 1.0, Minimum = 0, Maximum = 1, SmallChange = 0.1,
                SpinButtonPlacementMode = NumberBoxSpinButtonPlacementMode.Compact,
                ValidationMode = NumberBoxValidationMode.Disabled,
                HorizontalAlignment = HorizontalAlignment.Left, MinWidth = 230,
            };
            var symmetric = new CheckBox
            {
                Content = "Symmetric quantization (recommended for NPUs)", IsChecked = true,
            };
            var int4Options = new StackPanel { Spacing = 8 };
            int4Options.Children.Add(groupSize);
            int4Options.Children.Add(ratio);
            int4Options.Children.Add(symmetric);
            void UpdateInt4Visibility() => int4Options.Visibility =
                (format.SelectedItem as ComboBoxItem)?.Tag as string == "int4"
                    ? Visibility.Visible : Visibility.Collapsed;
            format.SelectionChanged += (_, _) => UpdateInt4Visibility();
            UpdateInt4Visibility();
            var description = new TextBox
            {
                Header = "Description (optional)", MaxLength = 500,
                PlaceholderText = "Optional description…",
            };

            var loadAfter = new CheckBox
            {
                Content = "Load automatically after preparation",
                IsChecked = !embeddings,
            };
            var layout = new StackPanel { Spacing = 12 };
            layout.Children.Add(new TextBlock
            {
                Text = "Remote source: " + model.Id + "\nBackend: " + model.Backend
                    + (devices.Mock ? "\nMock device discovery: not verified on hardware." : "")
                    + "\nCheck the publisher license, repository files, memory and disk requirements before proceeding. InferBridge will not execute remote repository code.",
                TextWrapping = TextWrapping.Wrap,
                IsTextSelectionEnabled = true,
            });
            layout.Children.Add(modelId);
            layout.Children.Add(modelName);
            layout.Children.Add(target);
            layout.Children.Add(format);
            layout.Children.Add(int4Options);
            layout.Children.Add(context);
            layout.Children.Add(output);
            layout.Children.Add(description);
            layout.Children.Add(loadAfter);

            var dialog = new ContentDialog
            {
                XamlRoot = ((FrameworkElement)Content).XamlRoot,
                Title = "Configure model download",
                Content = new ScrollViewer
                {
                    Content = layout,
                    MaxHeight = 420,
                    VerticalScrollBarVisibility = ScrollBarVisibility.Auto,
                },
                PrimaryButtonText = "Register and prepare",
                CloseButtonText = "Cancel",
                DefaultButton = ContentDialogButton.Close,
            };
            if (await dialog.ShowAsync() != ContentDialogResult.Primary
                || _closing.IsCancellationRequested) return;
            string weightFormat = (format.SelectedItem as ComboBoxItem)?.Tag as string ?? "int4";
            bool int4 = weightFormat == "int4";
            static int WholeNumber(double value) =>
                double.IsFinite(value) && value == Math.Truncate(value) && Math.Abs(value) <= 1_000_000
                    ? (int)value : -2; // Invalid values fail the client contract below.
            var request = new HuggingFaceDownloadRequest(
                modelId.Text.Trim(), modelName.Text.Trim(), model.Id,
                model.Backend, weightFormat,
                (target.SelectedItem as ComboBoxItem)?.Tag as string ?? "",
                WholeNumber(context.Value),
                embeddings ? 0 : WholeNumber(output.Value),
                loadAfter.IsChecked == true)
            {
                GroupSize = int4 ? (groupSize.SelectedItem as ComboBoxItem)?.Tag as int? : null,
                Ratio = int4 ? Math.Round(ratio.Value, 2) : null,
                Symmetric = int4 ? symmetric.IsChecked == true : null,
                Description = string.IsNullOrWhiteSpace(description.Text) ? null : description.Text.Trim(),
            };

            HfSearchSummary.Text = "Rechecking local catalog and device, then requesting preparation…";
            string result = await WithHuggingFaceAccessAsync(() => _backend.QueueHuggingFaceModelAsync(
                request, ApiKeyBox.Password, _closing.Token), catalogModelId: null);
            if (_closing.IsCancellationRequested) return;
            HfSearchSummary.Text = result;
            HfInfo.Severity = InfoBarSeverity.Success;
            HfInfo.Message = "Model added. Follow download and conversion progress in Model library.";
            // The model library is the authoritative place to monitor progress.
            await RefreshAsync();
            if (_closing.IsCancellationRequested) return;
            var selected = ModelsList.Items.OfType<ListViewItem>().FirstOrDefault(item =>
                (item.Tag as ModelInfo)?.Id == request.LocalId);
            if (selected is not null) ModelsList.SelectedItem = selected;
            NavigateTo("models");
            ShowModelsInfo(result, InfoBarSeverity.Success);
        }
        catch (Exception) when (_closing.IsCancellationRequested) { }
        catch (Exception error) when (!_closing.IsCancellationRequested)
        {
            HfInfo.Severity = InfoBarSeverity.Warning;
            HfInfo.Message = SafeHuggingFaceError(error);
            HfSearchSummary.Text = "Request not confirmed. Check the Model library before trying again; a timeout can occur after registration succeeds.";
        }
        finally
        {
            _hfPreparing = false;
            HfProgress.IsActive = false;
            if (!_closing.IsCancellationRequested) UpdateHuggingFaceButtons();
        }
    }

    private void HfOpenModel_Click(object sender, RoutedEventArgs args)
    {
        if (sender is not Button { Tag: string link }
            || !link.StartsWith("https://huggingface.co/", StringComparison.Ordinal))
            return;
        try
        {
            using var browser = Process.Start(new ProcessStartInfo(link)
            {
                UseShellExecute = true,
            });
        }
        catch (Exception error) when (!_closing.IsCancellationRequested)
        {
            HfSearchSummary.Text = "Could not open model page: " + SafeHuggingFaceError(error);
        }
    }
}
