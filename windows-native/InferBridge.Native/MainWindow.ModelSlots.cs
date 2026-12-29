using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;

namespace InferBridge.Native;

// Resident model slots on the Model library page: one chat, one embedding and one
// reranker model can stay loaded together. Each slot shows its model, engine-reported
// device and memory estimate, plus a per-slot Unload. Background polls only update text
// and never disable these controls (PickerRefresh rules); user actions do.
public sealed partial class MainWindow
{
    private IReadOnlyList<ModelSlot> _residentSlots = Array.Empty<ModelSlot>();
    private string _residentSlotsSignature = "";
    private readonly List<(Button Button, ModelSlot Slot)> _slotUnloadButtons = new();
    private Button? _slotReplicaButton;
    private bool _unloadingSlot;

    private void ApplyResidentSlots(IReadOnlyList<ModelSlot> slots)
    {
        _residentSlots = slots;
        string signature = string.Join("|", slots.Select(slot => slot.Summary + ":" + slot.CanUnload));
        if (signature == _residentSlotsSignature)
        {
            UpdateResidentSlotButtons();
            return;
        }
        _residentSlotsSignature = signature;
        ResidentSlotsRow.Children.Clear();
        _slotUnloadButtons.Clear();
        _slotReplicaButton = null;
        bool any = slots.Any(slot => slot.Resident);
        ResidentSlotsPanel.Visibility = any ? Visibility.Visible : Visibility.Collapsed;
        foreach (ModelSlot slot in slots)
        {
            var group = new StackPanel { Orientation = Orientation.Horizontal, Spacing = 6 };
            AutomationProperties.SetName(group, slot.Summary);
            group.Children.Add(Ui.Pill(slot.Summary, slot.Resident ? "accent" : "neutral"));
            if (slot.Resident)
            {
                var unload = new Button
                {
                    Content = Ui.IconLabel("\uE71A", "Unload"), MinHeight = 32, Tag = slot.Role,
                };
                AutomationProperties.SetName(unload,
                    "Unload " + slot.Name + " from the " + ModelSlot.Label(slot.Role).ToLowerInvariant() + " slot");
                ToolTipService.SetToolTip(unload, "Free this slot. Models in the other slots stay loaded.");
                unload.Click += SlotUnload_Click;
                group.Children.Add(unload);
                _slotUnloadButtons.Add((unload, slot));
                if (slot.Role == "chat" && slot.ModelId is { } chatModel)
                {
                    var spread = new Button
                    {
                        Content = Ui.IconLabel("\uE7F4", "More devices…"), MinHeight = 32, Tag = chatModel,
                    };
                    AutomationProperties.SetName(spread, "Run " + slot.Name + " on more devices");
                    ToolTipService.SetToolTip(spread,
                        "Load extra copies on CPU, GPU or NPU so several requests run at once. "
                        + "Each copy needs about the model's memory again.");
                    spread.Click += SlotReplicas_Click;
                    group.Children.Add(spread);
                    _slotReplicaButton = spread;
                }
            }
            ResidentSlotsRow.Children.Add(group);
        }
        UpdateResidentSlotButtons();
    }

    private void UpdateResidentSlotButtons()
    {
        bool idle = !_isManaging && !_chatBusy && !RefreshLocksControls && !_quitting && !_unloadingSlot;
        foreach (var (button, slot) in _slotUnloadButtons)
            button.IsEnabled = idle && slot.CanUnload;
        if (_slotReplicaButton is not null) _slotReplicaButton.IsEnabled = idle;
    }

    // Device replicas: extra copies of the loaded chat model on other devices. The engine
    // sends each request to the copy expected to finish first (app/device_replicas.py).
    // Same contract and wording as the web "More devices" panel.
    private async void SlotReplicas_Click(object sender, RoutedEventArgs args)
    {
        if (sender is not Button { Tag: string modelId } || _unloadingSlot || _isManaging || _chatBusy) return;
        _unloadingSlot = true;
        UpdateResidentSlotButtons();
        try
        {
            ReplicaStatus status = await _backend.ReplicasAsync(modelId, null, ApiKeyBox.Password, _closing.Token);
            var panel = new StackPanel { Spacing = 8, MaxWidth = 520 };
            foreach (string paragraph in new[]
            {
                "Loads extra copies of this chat model on the devices you tick. When several chats, apps or "
                    + "agents send requests at the same time, each request goes to the copy expected to finish "
                    + "it first, so more requests finish per minute.",
                "One chat is not faster: a reply always runs on one device. Each copy uses about as much memory "
                    + "as the model again; on Intel Core Ultra PCs the GPU and NPU share system RAM. Only one "
                    + "engine can use the NPU. Copies stay until the model is unloaded or the server restarts.",
                "Chat batching lets one CPU or GPU copy answer several chats at once. It uses extra memory "
                    + "for a shared cache and is not meant to speed up one reply. The server's "
                    + "OV_LLM_CHAT_BATCH_SIZE setting enables it.",
            })
            {
                var text = Ui.Text(paragraph);
                text.TextWrapping = TextWrapping.Wrap;
                panel.Children.Add(text);
            }
            string primary = status.PrimaryDevice ?? "";
            var boxes = new List<CheckBox>();
            var offered = status.Devices.Select(item => item.Device)
                .Concat(status.Copies.Select(copy => copy.Device)).Distinct();
            foreach (string device in offered)
            {
                bool isPrimary = primary == device || primary.StartsWith(device + ".", StringComparison.Ordinal);
                ReplicaCopy? copy = status.Copies.FirstOrDefault(item => item.Device == device);
                double? gib = status.Devices.FirstOrDefault(item => item.Device == device).MemoryGib;
                string detail = isPrimary ? "main copy"
                    : copy is not null
                        ? copy.StateLabel + " · " + copy.Served + " served"
                            + (copy.TokensPerSec is double tps ? " · " + tps.ToString("0.0") + " tok/s" : "")
                            + (copy.Message is { } message ? " · " + message : "")
                        : gib is double more ? "not used · needs about " + more.ToString("0.0") + " GB more memory"
                        : "not used";
                int capacity = isPrimary ? status.PrimaryGenerationCapacity : copy?.GenerationCapacity ?? 1;
                if (capacity > 1) detail += " · up to " + capacity + " chats at once";
                var box = new CheckBox
                {
                    Content = device + " — " + detail, Tag = device,
                    IsChecked = isPrimary || copy is not null, IsEnabled = !isPrimary,
                };
                AutomationProperties.SetName(box, device + ": " + detail);
                boxes.Add(box);
                panel.Children.Add(box);
            }
            var dialog = new ContentDialog
            {
                XamlRoot = ((FrameworkElement)Content).XamlRoot,
                Title = "Run on more devices",
                Content = new ScrollViewer { Content = panel },
                PrimaryButtonText = "Apply",
                CloseButtonText = "Cancel",
                DefaultButton = ContentDialogButton.Close,
            };
            if (await dialog.ShowAsync() != ContentDialogResult.Primary || _closing.IsCancellationRequested) return;
            string[] chosen = boxes.Where(box => box.IsEnabled && box.IsChecked == true)
                .Select(box => (string)box.Tag).ToArray();
            await _backend.ReplicasAsync(modelId, chosen, ApiKeyBox.Password, _closing.Token);
            ShowModelsInfo(chosen.Length > 0
                ? "Loading copies on " + string.Join(", ", chosen)
                    + ". The chat slot shows each copy's state; requests keep using the ready ones."
                : "Extra copies removed.", InfoBarSeverity.Success);
        }
        catch (Exception) when (_closing.IsCancellationRequested) { return; }
        catch (Exception error)
        {
            ShowModelsInfo(SafeError(error), InfoBarSeverity.Error);
        }
        finally
        {
            _unloadingSlot = false;
            UpdateResidentSlotButtons();
        }
        if (!_closing.IsCancellationRequested) await RefreshAsync();
    }

    private async void SlotUnload_Click(object sender, RoutedEventArgs args)
    {
        if (sender is not Button { Tag: string role } || _unloadingSlot || _isManaging || _chatBusy) return;
        _unloadingSlot = true;
        UpdateResidentSlotButtons();
        try
        {
            ShowModelsInfo(await _backend.UnloadSlotAsync(role, ApiKeyBox.Password, _closing.Token),
                InfoBarSeverity.Success);
        }
        catch (Exception) when (_closing.IsCancellationRequested) { return; }
        catch (Exception error)
        {
            ShowModelsInfo(SafeError(error), InfoBarSeverity.Error);
        }
        finally
        {
            _unloadingSlot = false;
        }
        if (!_closing.IsCancellationRequested) await RefreshAsync();
    }

    /// <summary>After a combined-memory / NPU refusal, ask before loading anyway.</summary>
    private async Task OfferLoadAnywayAsync(ModelInfo model, string? device, int? contextTokens, string reason,
        CombinedTarget? combinedTarget = null)
    {
        (string? hint, string? distribution) = TargetOptions(combinedTarget, device);
        var body = Ui.Text(reason + "\n\nLoading anyway may slow this PC or fail to compile.");
        body.TextWrapping = TextWrapping.Wrap;
        var dialog = new ContentDialog
        {
            XamlRoot = ((FrameworkElement)Content).XamlRoot,
            Title = "Not enough room for " + model.Name,
            Content = body,
            PrimaryButtonText = "Load anyway",
            CloseButtonText = "Cancel",
            DefaultButton = ContentDialogButton.Close,
        };
        if (await dialog.ShowAsync() != ContentDialogResult.Primary || _closing.IsCancellationRequested)
        {
            ShowModelsInfo(reason, InfoBarSeverity.Warning);
            return;
        }
        try
        {
            ShowModelsInfo(await _backend.ChangeModelAsync(model, ModelAction.Load, ApiKeyBox.Password,
                _closing.Token, device, contextTokens, allowResourceRisk: true,
                performanceHint: hint, modelDistribution: distribution), InfoBarSeverity.Success);
        }
        catch (Exception) when (_closing.IsCancellationRequested) { }
        catch (Exception error)
        {
            ShowModelsInfo(SafeError(error), InfoBarSeverity.Error);
        }
    }
}
