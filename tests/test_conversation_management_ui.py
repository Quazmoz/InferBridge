from __future__ import annotations

from app import conversation_management_ui, ui_registry

_CONVERSATION_MANAGEMENT = ("ovllm-conversation-management-extension",)


def test_conversation_management_ui_is_injected_once() -> None:
    conversation_management_ui.install_conversation_management_extension()
    first = ui_registry.render_only("<html><body></body></html>", _CONVERSATION_MANAGEMENT)
    second = ui_registry.render_only(first, _CONVERSATION_MANAGEMENT)

    assert first.count('id="ovllm-conversation-management-extension"') == 1
    assert second.count('id="ovllm-conversation-management-extension"') == 1
    assert "Search conversation titles and messages" in first
    assert "Conversation storage" in first
    assert "inferbridge-conversation" in first
    assert "Export Markdown" in first
    assert "Export JSON" in first
    assert "Import JSON" in first
    assert "Clear all local chats" in first
    assert "local to this browser profile" in first
    assert "pendingModelId" in first


def test_conversation_management_keeps_existing_chat_storage_schema() -> None:
    script = conversation_management_ui.CONVERSATION_MANAGEMENT_JS

    assert "ovllm.chatRetention.v1" in script
    assert "CHATS_KEY" in script
    assert "ACTIVE_CHAT_KEY" in script
    assert "localStorage.setItem(CHATS_KEY" in script
    assert "localStorage.removeItem(LEGACY_STORAGE_KEY)" in script
    assert "pinned" in script
    assert "archived" in script
    assert "manualTitle" in script


def test_conversation_management_guards_failed_local_storage_mutations() -> None:
    script = conversation_management_ui.CONVERSATION_MANAGEMENT_JS

    assert "restoreStorageValue" in script
    assert "previousChats = localStorage.getItem(CHATS_KEY)" in script
    assert "restoreStorageValue(CHATS_KEY, previousChats)" in script
    assert "chats = chats.filter(candidate => candidate !== copy)" in script
    assert "chat.pinned = previous.pinned" in script
    assert "chat.archived = previous.archived" in script
    assert "chat.title = previous.title" in script
    assert "storageWritableForDeletion" in script
    assert "The conversation was not deleted" in script


def test_conversation_management_clears_transient_chat_state_and_traps_rename_focus() -> None:
    script = conversation_management_ui.CONVERSATION_MANAGEMENT_JS

    assert "appElement.inert = true" in script
    assert "appElement.inert = false" in script
    assert "event.key !== 'Tab'" in script
    assert "queuedPrompt = null" in script
    assert "queuedChat = null" in script
    assert "activeLoaderBubble = null" in script
    assert "waitingForModelId = null" in script
    assert "userInput.value = ''" in script
    assert "aria-pressed" in script
    assert "safeTimestamp" in script
    assert "MAX_DATE_MS" in script
    assert "['user', 'assistant'].includes(message?.role)" in script


def test_native_message_timestamps_survive_browser_json_round_trip() -> None:
    script = conversation_management_ui.CONVERSATION_MANAGEMENT_JS
    assert "function messageTimestamp(value)" in script
    assert script.count("if (timestamp !== null) output.timestamp = timestamp;") == 2
    assert "Number.isSafeInteger(value)" in script
    assert "value <= 253402300799999" in script


def test_native_message_timestamp_validation_matches_exchange_bounds() -> None:
    import shutil
    import subprocess

    import pytest

    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is not installed")
    source = conversation_management_ui.CONVERSATION_MANAGEMENT_JS
    start = source.index("function messageTimestamp(")
    end = source.index("function exportableMessages(", start)
    program = (
        source[start:end]
        + """
const assert = require('node:assert/strict');
for (const valid of [0,-62135596800000,253402300799999,1797130800000]) {
  assert.equal(messageTimestamp(valid),valid);
}
for (const invalid of [null,undefined,'123',1.5,NaN,Infinity,253402300800000]) {
  assert.equal(messageTimestamp(invalid),null);
}
"""
    )
    subprocess.run([node, "-e", program], check=True, capture_output=True, timeout=30)
