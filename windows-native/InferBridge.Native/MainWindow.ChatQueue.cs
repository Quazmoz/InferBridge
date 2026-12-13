using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;

namespace InferBridge.Native;

public sealed partial class MainWindow
{
    private QueuedChatPrompt? _queuedChatPrompt;
    private string? _verifiedChatSessionNonce;
    private string? _preparingChatModelId;
    private string? _queueNotice;
    private readonly Dictionary<string, ParkedChatDraft> _parkedChatDrafts = new(StringComparer.Ordinal);
    private bool _pendingDraftDialogOpen;

    private void ParkCurrentQueuedPrompt()
    {
        if (_queuedChatPrompt is not { } queued) return;
        if (queued.ExpiresUtc <= DateTimeOffset.UtcNow)
        {
            ClearQueuedChatPrompt("Queued prompt expired. The text remains in the composer.");
            return;
        }
        if (queued.Prompt != PromptBox.Text.Trim() || _pendingImages.Count > 0)
        {
            ClearQueuedChatPrompt("Composer changed. The current draft is kept.");
            return;
        }
        UpdatePendingDraftControls();
        try
        {
            if (_parkedChatDrafts.Count >= ParkedChatDraft.MaximumDrafts)
                throw new InvalidDataException("Pending drafts are full.");
            var draft = ParkedChatDraft.FromQueue(queued, _turns);
            _parkedChatDrafts.Add(draft.Id, draft);
        }
        catch (Exception error) when (IsHistoryStorageError(error))
        {
            ClearQueuedChatPrompt("Could not park the queued prompt. The current draft is kept.");
            return;
        }
        ClearQueuedChatPrompt();
        PromptBox.Text = string.Empty;
        _queueNotice = "Queued text parked. Open Pending drafts to recover it.";
        UpdateQueuedChatPromptUi();
    }

    private bool CanLeaveChatComposer()
    {
        ParkCurrentQueuedPrompt();
        if (string.IsNullOrWhiteSpace(PromptBox.Text) && _pendingImages.Count == 0) return true;
        ShowChatInfo("Current draft kept", "Park or clear the current prompt and remove attached images before switching conversations.",
            InfoBarSeverity.Warning);
        return false;
    }

    private bool CanParkUnqueuedDraft => !string.IsNullOrWhiteSpace(PromptBox?.Text)
        && _pendingImages.Count == 0 && SelectedModelId is string modelId
        && (_turns.Count == 0 || modelId == _conversationModelId);

    private void UpdatePendingDraftControls()
    {
        if (PendingDraftsButton is null || ParkPromptButton is null) return;
        foreach (string id in _parkedChatDrafts.Where(row => row.Value.ExpiresUtc <= DateTimeOffset.UtcNow)
            .Select(row => row.Key).ToArray())
            _parkedChatDrafts.Remove(id);
        PendingDraftsButton.Content = _parkedChatDrafts.Count == 0 ? "Pending drafts"
            : "Pending drafts (" + _parkedChatDrafts.Count + ")";
        PendingDraftsButton.IsEnabled = !_chatBusy && !_isManaging && !_quitting
            && !_pendingDraftDialogOpen && !_closing.IsCancellationRequested;
        bool canPark = _queuedChatPrompt is not null || CanParkUnqueuedDraft;
        ParkPromptButton.Visibility = canPark ? Visibility.Visible : Visibility.Collapsed;
        ParkPromptButton.IsEnabled = canPark && !_chatBusy && !_isManaging && !_quitting
            && !_pendingDraftDialogOpen && !_closing.IsCancellationRequested;
    }

    private void ParkPromptButton_Click(object sender, RoutedEventArgs args)
    {
        if (_chatBusy || _isManaging || _quitting || _pendingDraftDialogOpen
            || _closing.IsCancellationRequested) return;
        if (_queuedChatPrompt is not null)
        {
            ParkCurrentQueuedPrompt();
            UpdateChatButtons();
            return;
        }
        if (!CanParkUnqueuedDraft || SelectedModelId is not string modelId) return;
        UpdatePendingDraftControls();
        try
        {
            if (_parkedChatDrafts.Count >= ParkedChatDraft.MaximumDrafts)
                throw new InvalidDataException("Pending drafts are full.");
            var draft = ParkedChatDraft.Create(modelId, PromptBox.Text, _generationOptions,
                _systemPrompt, DateTimeOffset.UtcNow.AddHours(24), _turns);
            _parkedChatDrafts.Add(draft.Id, draft);
            ClearQueuedChatPrompt();
            PromptBox.Text = string.Empty;
            _queueNotice = "Text parked for 24 hours. Open Pending drafts to recover or save it.";
        }
        catch (Exception error) when (IsHistoryStorageError(error))
        {
            ShowChatInfo("Draft not parked", "Pending drafts are full or this draft exceeds the recovery limits. Your text remains in the composer.",
                InfoBarSeverity.Warning);
        }
        UpdateChatButtons();
    }

    private async void PendingDraftsButton_Click(object sender, RoutedEventArgs args)
    {
        if (_chatBusy || _isManaging || _quitting || _pendingDraftDialogOpen
            || _closing.IsCancellationRequested) return;
        _pendingDraftDialogOpen = true;
        UpdatePendingDraftControls();
        try
        {
            var store = ParkedDraftStore.ForCurrentInstallation();
            var saved = store.Read();
            var now = DateTimeOffset.UtcNow;
            var drafts = saved.Concat(_parkedChatDrafts.Values)
                .GroupBy(item => item.Id).Select(group => group.Last())
                .OrderBy(item => item.ExpiresUtc).ToArray();
            var picker = new ComboBox
            {
                Header = "Choose a pending text draft",
                HorizontalAlignment = HorizontalAlignment.Stretch,
            };
            foreach (var draft in drafts)
                picker.Items.Add(new ComboBoxItem
                {
                    Content = (draft.ExpiresUtc <= now ? "Expired · " : "")
                        + (saved.Any(item => item.Id == draft.Id) ? "Saved · " : "")
                        + draft.Label,
                    Tag = draft,
                });
            if (picker.Items.Count > 0) picker.SelectedIndex = 0;
            var panel = new StackPanel { Spacing = 10 };
            panel.Children.Add(Ui.Text("Parked prompts never run in the background. Opening restores a draft as a new chat; review it and select Send or Queue again. Park or clear any unsent text and remove attached images before opening another draft. Save locally writes readable text, including its transcript and system prompt, to this PC. Saved copies stay in Pending drafts until discarded or expired and reclaimed by a later save; expired copies cannot be opened."));
            panel.Children.Add(picker);
            if (drafts.Length == 0)
                panel.Children.Add(Ui.Text("No pending drafts. Choose a chat model, write a text prompt and select Park prompt, or queue a prompt and switch chats."));
            var dialog = new ContentDialog
            {
                XamlRoot = ((FrameworkElement)Content).XamlRoot,
                Title = "Pending drafts",
                Content = panel,
                PrimaryButtonText = "Open draft",
                SecondaryButtonText = "Save locally",
                CloseButtonText = "Close",
                IsPrimaryButtonEnabled = drafts.Length > 0,
                IsSecondaryButtonEnabled = drafts.Length > 0,
                DefaultButton = ContentDialogButton.Close,
            };
            var preview = Ui.Text("");
            panel.Children.Add(preview);
            var discard = new Button { Content = "Discard selected draft", IsEnabled = drafts.Length > 0 };
            void UpdateSelection()
            {
                var choice = (picker.SelectedItem as ComboBoxItem)?.Tag as ParkedChatDraft;
                bool active = choice is not null && choice.ExpiresUtc > DateTimeOffset.UtcNow;
                dialog.IsPrimaryButtonEnabled = active;
                dialog.IsSecondaryButtonEnabled = active && !saved.Any(entry => entry.Id == choice!.Id);
                discard.IsEnabled = choice is not null;
                preview.Text = choice is null ? "" : "Expires " + choice.ExpiresUtc.ToLocalTime().ToString("g")
                    + " · " + choice.Turns.Count + " transcript messages\n"
                    + choice.Prompt[..Math.Min(600, choice.Prompt.Length)]
                    + (choice.Prompt.Length > 600 ? "…" : "");
            }
            picker.SelectionChanged += (_, _) => UpdateSelection();
            UpdateSelection();
            discard.Click += (_, _) =>
            {
                if (picker.SelectedItem is not ComboBoxItem { Tag: ParkedChatDraft item }) return;
                try
                {
                    if (saved.Any(entry => entry.Id == item.Id))
                        store.Remove(saved.Single(entry => entry.Id == item.Id));
                    _parkedChatDrafts.Remove(item.Id);
                    picker.Items.Remove(picker.SelectedItem);
                    if (picker.Items.Count > 0) picker.SelectedIndex = 0;
                    UpdateSelection();
                    UpdatePendingDraftControls();
                }
                catch (Exception error) when (IsHistoryStorageError(error))
                {
                    ShowChatInfo("Draft not discarded", "Local pending storage could not be safely updated.",
                        InfoBarSeverity.Warning);
                }
            };
            panel.Children.Add(discard);
            var result = await dialog.ShowAsync();
            if (_closing.IsCancellationRequested || _chatBusy || _isManaging
                || picker.SelectedItem is not ComboBoxItem { Tag: ParkedChatDraft selected }) return;
            if (result == ContentDialogResult.Secondary)
            {
                store.Save(selected, DateTimeOffset.UtcNow);
                _parkedChatDrafts.Remove(selected.Id);
                ShowChatInfo("Draft saved locally", "It can be opened after restarting InferBridge. Nothing will send automatically.",
                    InfoBarSeverity.Success);
            }
            else if (result == ContentDialogResult.Primary)
            {
                if (selected.ExpiresUtc <= DateTimeOffset.UtcNow)
                    throw new InvalidDataException("This draft expired. Discard it from Pending drafts.");
                // Preserve the current composer, including attachments and an expired queue.
                // Never consume a saved draft until it can safely replace the current text.
                if (_pendingImages.Count > 0)
                {
                    ShowChatInfo("Current draft kept", "Remove attached images before opening another draft.",
                        InfoBarSeverity.Warning);
                    return;
                }
                ParkCurrentQueuedPrompt();
                if (!string.IsNullOrWhiteSpace(PromptBox.Text))
                {
                    ShowChatInfo("Current draft kept", "Park or clear the current prompt before opening another draft.",
                        InfoBarSeverity.Warning);
                    return;
                }
                // Keep the saved recovery copy until explicit discard. A failed restore
                // or process exit must not destroy the only durable copy.
                // Opening never authorizes a generation request.
                _currentConversationId = Guid.NewGuid().ToString("N");
                _conversationModelId = selected.ModelId;
                _ejectedModelId = null;
                _turns.Clear();
                _turns.AddRange(selected.Turns);
                ResetGenerationSettings();
                _generationOptions = selected.Generation;
                _systemPrompt = selected.SystemPrompt;
                MaxTokensBox.Value = selected.Generation.MaxTokens;
                TemperatureBox.Value = selected.Generation.Temperature;
                TopPBox.Value = selected.Generation.TopP;
                SystemPromptBox.Text = selected.SystemPrompt ?? "";
                ChatHistory.Items.Clear();
                foreach (var turn in _turns)
                    AppendChat(turn.Role == "user" ? "You" : "InferBridge", turn.Content, turn: turn);
                var option = ChatModelPicker.Items.Cast<ComboBoxItem>()
                    .FirstOrDefault(item => (string?)item.Tag == selected.ModelId);
                _updatingModelPicker = true;
                try { ChatModelPicker.SelectedItem = option; }
                finally { _updatingModelPicker = false; }
                PromptBox.Text = selected.Prompt;
                RefreshSavedChats();
                UpdateChatEmptyState();
                UpdateChatButtons();
                ScheduleContextBudget();
                _parkedChatDrafts.Remove(selected.Id);
                ShowChatInfo("Pending draft opened", option is null
                    ? "Original model unavailable. Install it before sending."
                    : "Review the draft and select Send or Queue. Nothing was sent automatically.",
                    InfoBarSeverity.Informational);
            }
        }
        catch (Exception error) when (IsHistoryStorageError(error))
        {
            ShowChatInfo("Pending draft unavailable", "The draft or local storage could not be safely opened or updated. Existing files were preserved.",
                InfoBarSeverity.Warning);
        }
        finally
        {
            _pendingDraftDialogOpen = false;
            if (!_closing.IsCancellationRequested) UpdateChatButtons();
        }
    }

    private bool ChatPreparationReady => !_chatBusy && !_quitting && !_allowClose
        && !_closing.IsCancellationRequested && _engineConnected && _rejectedApiKey is null
        && !string.IsNullOrEmpty(_verifiedChatSessionNonce) && !ChatModelRebuilding
        && SelectedChatModel is { IsChatModel: true } model
        && (_turns.Count == 0 || model.Id == _conversationModelId);

    private bool CanQueueChatPrompt => ChatPreparationReady
        && SelectedChatModel is { } model
        && (model.PreparingForChat || model.Id == _preparingChatModelId);

    private ModelAction? ChatPreparationAction => ChatPreparationReady && !_isManaging
        && !_isRefreshing && !_ejecting && !_closePromptOpen && _pendingModels is null
        ? SelectedChatModel?.ChatPreparationAction : null;

    private void UpdateQueuedChatPromptUi()
    {
        if (QueueChatPromptButton is null || QueuedChatPromptText is null) return;
        UpdatePendingDraftControls();
        bool pending = _queuedChatPrompt is not null;
        ModelAction? action = ChatPreparationAction;
        bool hasText = !string.IsNullOrWhiteSpace(PromptBox?.Text);
        QueueChatPromptButton.Visibility = pending || CanQueueChatPrompt || action is not null
            ? Visibility.Visible : Visibility.Collapsed;
        QueueChatPromptButton.IsEnabled = !_quitting && !_closing.IsCancellationRequested;
        string label = pending ? "Cancel queued prompt"
            : CanQueueChatPrompt ? "Queue prompt"
            : action == ModelAction.Download ? (hasText ? "Download and send" : "Download and load")
            : hasText ? "Load and send" : "Load model";
        QueueChatPromptButton.Content = label;
        AutomationProperties.SetName(QueueChatPromptButton, label);
        ToolTipService.SetToolTip(QueueChatPromptButton, pending ? "Keep the draft without sending it."
            : CanQueueChatPrompt ? "Send this text automatically once the selected model is ready."
            : "Prepare the selected model. A nonempty text prompt will send once the model is ready.");
        QueuedChatPromptText.Text = pending
            ? "Prompt queued. It will send once this model is ready. Editing the draft cancels it."
            : _queueNotice ?? "";
        QueuedChatPromptText.Visibility = QueuedChatPromptText.Text.Length > 0
            ? Visibility.Visible : Visibility.Collapsed;
    }

    private void ClearQueuedChatPrompt(string? notice = null)
    {
        if (_queuedChatPrompt is null && _queueNotice is null) return;
        _queuedChatPrompt = null;
        _queueNotice = notice;
        UpdateQueuedChatPromptUi();
    }

    private async void QueueChatPromptButton_Click(object sender, RoutedEventArgs args)
    {
        if (_queuedChatPrompt is not null)
        {
            ClearQueuedChatPrompt("Queued prompt cancelled. The draft is kept.");
            UpdateChatButtons();
            return;
        }
        if (SelectedChatModel is not { } model || _verifiedChatSessionNonce is not string session)
            return;
        bool preparing = CanQueueChatPrompt;
        ModelAction? action = preparing ? null : ChatPreparationAction;
        if (!preparing && action is null) return;
        string prompt = PromptBox.Text.Trim();
        if (_pendingImages.Count > 0 || (preparing && prompt.Length == 0))
        {
            _queueNotice = "Queue a text-only prompt; send attachments once the model is ready.";
            UpdateQueuedChatPromptUi();
            return;
        }
        if (prompt.Length > 0 && !CanUseGenerationOptions(model.Id, _generationOptions, out string reason))
        {
            _queueNotice = reason;
            UpdateQueuedChatPromptUi();
            return;
        }
        _queueNotice = null;
        if (prompt.Length > 0)
        {
            UpdatePendingDraftControls();
            if (_parkedChatDrafts.Count >= ParkedChatDraft.MaximumDrafts)
            {
                _queueNotice = "Pending drafts are full. Open or discard a parked draft before queueing another.";
                UpdateQueuedChatPromptUi();
                return;
            }
            var queued = new QueuedChatPrompt(_currentConversationId, model.Id, session,
                prompt, _generationOptions, _systemPrompt, DateTimeOffset.UtcNow.AddHours(24));
            try { _ = ParkedChatDraft.FromQueue(queued, _turns); }
            catch (Exception error) when (IsHistoryStorageError(error))
            {
                _queueNotice = "This conversation exceeds the recoverable draft limits. Send when ready.";
                UpdateQueuedChatPromptUi();
                return;
            }
            _queuedChatPrompt = queued;
        }
        if (action is ModelAction start)
        {
            // Explicit user action only. The normal model path owns confirmation,
            // gated access, conversion, device selection and error handling.
            await ManageModelAsync(start, model, fromChat: true);
        }
        else UpdateChatButtons();
    }

    // Called only after a completed inventory refresh. Polls cannot replay a consumed
    // prompt, and changed inputs or a restarted engine require a fresh explicit send.
    private async Task TryDispatchQueuedChatPromptAsync(BackendSnapshot snapshot)
    {
        if (_queuedChatPrompt is not { } queued) return;
        if (!queued.Matches(_currentConversationId, SelectedModelId, PromptBox.Text.Trim(),
            _generationOptions, _systemPrompt, _pendingImages.Count > 0, DateTimeOffset.UtcNow)
            || _verifiedChatSessionNonce != queued.SessionNonce)
        {
            ClearQueuedChatPrompt("Chat, settings or engine changed; the queued prompt was not sent.");
            UpdateChatButtons();
            return;
        }
        QueuedPromptDecision decision = queued.Evaluate(snapshot);
        if (decision == QueuedPromptDecision.Cancel)
        {
            ClearQueuedChatPrompt("Model preparation ended without a ready model. The draft is kept.");
            UpdateChatButtons();
            return;
        }
        if (decision != QueuedPromptDecision.Send || _pendingModels is not null || _chatBusy
            || _isRefreshing || _isManaging || ChatModelRebuilding || _quitting || _allowClose
            || _closePromptOpen || _pendingDraftDialogOpen || _closing.IsCancellationRequested
            || SelectedChatModel?.Status != "loaded") return;

        // Consume before the first await. GenerateReplyAsync retains the draft on
        // refusal, timeout or cancellation; there is never an automatic retry.
        ClearQueuedChatPrompt();
        await GenerateReplyAsync(regenerate: false);
        if (!_closing.IsCancellationRequested) UpdateChatButtons();
    }
}
