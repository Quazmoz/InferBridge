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
            _queuedChatPrompt = new QueuedChatPrompt(_currentConversationId, model.Id, session,
                prompt, _generationOptions, _systemPrompt, DateTimeOffset.UtcNow.AddHours(24));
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
            || _closePromptOpen || _closing.IsCancellationRequested
            || SelectedChatModel?.Status != "loaded") return;

        // Consume before the first await. GenerateReplyAsync retains the draft on
        // refusal, timeout or cancellation; there is never an automatic retry.
        ClearQueuedChatPrompt();
        await GenerateReplyAsync(regenerate: false);
        if (!_closing.IsCancellationRequested) UpdateChatButtons();
    }
}
