local function render(state)
    state = state or {}
    local call = state.call or {}
    local incoming = call.stage == "Incoming call"
    barWidget.setGlyph(incoming and "phone-incoming" or call.id and "phone-call" or "phone")
    barWidget.setGlyphColor(call.id and "primary" or "on_surface")
    barWidget.setTooltip("Voipy · " .. (call.stage or state.status or "Starting…") .. "\nRight-click for panel settings")
end

function onClick()
    noctalia.togglePanel("voipy/voipy:phone-panel")
end

function onRightClick()
    noctalia.openSettings()
end

render(noctalia.state.get("phone"))
noctalia.state.watch("phone", render)
