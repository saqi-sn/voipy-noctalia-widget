local numbers = require("./recent_number.luau")
local state = noctalia.state.get("phone") or {}
local tab = "Dialer"
local opened = false
local target = ""
local linkError
local revision = 0
local draft = {}
local confirmingClear = false
local render

local function send(action, fields)
    if state.pending or not state.available then return end
    local request = fields or {}
    request.action = action
    noctalia.state.set("request", request)
end

local function label(text, size, color, weight)
    return ui.label({ text = text, fontSize = size, color = color, fontWeight = weight, maxLines = 1 })
end

local function button(text, callback, options)
    options = options or {}
    options.text = text
    options.onClick = callback
    options.controlSize = options.controlSize or "sm"
    return ui.button(options)
end

local function selectTab(value)
    tab = value
    confirmingClear = false
    if value == "Account" then
        local profile = state.profile or {}
        draft = { user = profile.user or "", host = profile.host or "", auth = profile.auth or "",
                  password = "", transport = profile.transport or "udp" }
    end
    render()
end

local function setTarget(value)
    linkError = nil
    revision += 1
    target = value
    render()
end

local function dialer(call, busy)
    local active = call.id ~= nil
    local connected = call.connected == true
    local canDial = not busy and not active and state.status == "Registered"
    local function dial()
        if canDial and #noctalia.string.trim(target) > 0 then
            send("dial", { target = target })
        end
    end
    local rows = {
        ui.row({ gap = 6 }, {
            ui.input({ key = "target-" .. revision, value = target, placeholder = "Number or SIP address",
                flexGrow = 1, focus = not active, enabled = not active,
                onChange = function(value)
                                    target = value
                                    if linkError then linkError = nil; render() end
                                end,
                onSubmit = function(value) target = value; dial() end }),
            button(nil, function()
                setTarget(string.sub(target, 1, (utf8.offset(target, -1) or 1) - 1))
            end, { glyph = "backspace", tooltip = "Delete last character", enabled = not active, controlSize = "md" }),
        }),
    }
    for _, digits in ipairs({ {"1", "2", "3"}, {"4", "5", "6"}, {"7", "8", "9"}, {"*", "0", "#"} }) do
        local keys = {}
        for _, digit in ipairs(digits) do
            table.insert(keys, button(digit, function()
                if connected then send("dtmf", { callId = call.id, digit = digit })
                else setTarget(target .. digit) end
            end, { flexGrow = 1, height = 37, fontSize = 17, enabled = not active or (connected and not busy) }))
        end
        table.insert(rows, ui.row({ gap = 6 }, keys))
    end
    if not active then
        table.insert(rows, button("Call", dial, { glyph = "phone", variant = "primary", enabled = canDial, controlSize = "md" }))
    else
        local controls = {}
        if call.stage == "Incoming call" then
            table.insert(controls, button("Answer", function() send("accept", { callId = call.id }) end,
                { glyph = "phone", variant = "primary", flexGrow = 1, enabled = not busy }))
        elseif connected then
            table.insert(controls, button(call.muted and "Unmute" or "Mute", function()
                send("mute", { callId = call.id })
            end, { glyph = call.muted and "microphone-off" or "microphone", flexGrow = 1, enabled = not busy }))
        end
        table.insert(controls, button(call.stage == "Incoming call" and "Decline" or "Hang up", function()
            send("hangup", { callId = call.id })
        end, { glyph = "phone-off", variant = "destructive", flexGrow = 1, enabled = not busy }))
        table.insert(rows, ui.row({ gap = 6 }, controls))
        if connected then
            table.insert(rows, button(call.recording and "Stop recording" or "Record call", function()
                send("record", { callId = call.id })
            end, { variant = call.recording and "destructive" or "secondary", enabled = not busy }))
        end
    end
    return ui.column({ key = "dialer", gap = 7 }, rows)
end

local function recents(busy)
    local rows = {}
    for index, entry in ipairs(state.history or {}) do
        local direction = entry.direction == "incoming" and "Incoming" or "Outgoing"
        local when = noctalia.formatTime("%b %d · %H:%M", entry.time)
        local number = numbers.fromRecent(entry.target)
        table.insert(rows, ui.row({ key = "recent-" .. index, gap = 8, padding = 8,
            align = "center", radius = 8, fill = "surface_container" }, {
            ui.glyph({ name = entry.direction == "incoming" and "phone-incoming" or "phone-outgoing", size = 17 }),
            ui.column({ gap = 3, flexGrow = 1 }, {
                label(entry.target, 13, "on_surface", "semibold"),
                label(direction .. " · " .. entry.outcome .. " · " .. when, 11, "on_surface_variant"),
            }),
            button(nil, function()
                if not number then return end
                target = number
                revision += 1
                selectTab("Dialer")
            end, { glyph = "arrow-right", variant = "ghost", enabled = number ~= nil,
                tooltip = number and "Use number in dialer" or "No phone number in this SIP address" }),
        }))
    end
    if #rows == 0 then
        return ui.column({ key = "recents", gap = 8, paddingV = 16 }, {
            label("No recent calls", 15, "on_surface", "semibold"),
            label("Finished calls appear here.", 13, "on_surface_variant"),
        })
    end
    return ui.column({ key = "recents", gap = 8, flexGrow = 1 }, {
        ui.scroll({ flexGrow = 1, gap = 6 }, rows),
        button(confirmingClear and "Confirm clear history" or "Clear history", function()
            if confirmingClear then send("clear") end
            confirmingClear = not confirmingClear
            render()
        end, { variant = confirmingClear and "destructive" or "ghost", enabled = not busy }),
    })
end

local function account(call, busy)
    local function field(key, title, placeholder, password)
        return ui.column({ gap = 3 }, {
            label(title, 12, "on_surface_variant"),
            ui.input({ key = key, value = draft[key], placeholder = placeholder, password = password,
                controlSize = "sm", onChange = function(value) draft[key] = value end }),
        })
    end
    local transports = { "udp", "tcp", "tls" }
    return ui.scroll({ key = "account", flexGrow = 1, gap = 7 }, {
        field("user", "SIP username", "e.g. 101"),
        field("host", "SIP server", "e.g. sip.example.com:5060"),
        field("auth", "Authentication username · optional", "Defaults to SIP username"),
        field("password", "Password", "Leave blank to keep existing password", true),
        ui.row({ gap = 6, align = "center" }, {
            label("Transport", 12, "on_surface_variant"),
            ui.select({ options = { "UDP", "TCP", "TLS" }, selectedIndex = (table.find(transports, draft.transport) or 1) - 1,
                flexGrow = 1, controlSize = "sm", onChange = function(index)
                    draft.transport = transports[(tonumber(index) or 0) + 1] or "udp"
                    render()
                end }),
        }),
        ui.row({ gap = 6 }, {
            button("Save & connect", function()
                local profile = table.clone(draft)
                for _, key in ipairs({"user", "host", "auth"}) do profile[key] = noctalia.string.trim(profile[key]) end
                send("save", { profile = profile })
            end, { variant = "primary", flexGrow = 1, enabled = not busy and not call.id }),
            button("Retry", function() send("retry") end,
                { enabled = not busy and not call.id and (state.profile or {}).user ~= nil }),
        }),
    })
end

render = function()
    if not opened then return end
    local call = state.call or {}
    local busy = state.pending or not state.available
    local tabs = {}
    for _, name in ipairs({"Dialer", "Recents", "Account"}) do
        table.insert(tabs, button(name, function() selectTab(name) end,
            { flexGrow = 1, selected = tab == name, variant = tab == name and "secondary" or "ghost" }))
    end
    local items = {
        ui.row({ gap = 10, align = "center" }, {
            ui.glyph({ name = "phone", color = "primary", size = 21 }),
            ui.column({ gap = 2, flexGrow = 1 }, {
                label("Voipy", 19, "on_surface", "bold"),
                label(state.status or "Starting Voipy…", 12,
                    state.status == "Registered" and "primary" or "on_surface_variant"),
            }),
            button(nil, panel.close, { glyph = "x", variant = "ghost", tooltip = "Close" }),
        }),
        ui.row({ gap = 4, padding = 3, radius = 8, fill = "surface_container" }, tabs),
    }
    if call.id then
        table.insert(items, ui.column({ padding = 8, gap = 3, radius = 8, fill = "primary_container" }, {
            label(call.stage .. (call.recording and " · Recording" or ""), 13, "on_primary_container", "bold"),
            label(call.target, 12, "on_primary_container"),
        }))
    end
    if linkError then
        table.insert(items, ui.label({ text = linkError, fontSize = 12, color = "error", maxLines = 3 }))
    elseif state.detail and state.detail ~= "" then
        table.insert(items, ui.label({ text = state.detail, fontSize = 12, color = "error", maxLines = 3 }))
    elseif state.notice and state.notice ~= "" then
        table.insert(items, ui.label({ text = state.notice, fontSize = 12, color = "on_surface_variant", maxLines = 2 }))
    elseif not call.id and state.status == "Not configured" and tab ~= "Account" then
        table.insert(items, label("Add your SIP account to get started.", 12, "on_surface_variant"))
    end
    table.insert(items, tab == "Dialer" and dialer(call, busy) or tab == "Recents" and recents(busy) or account(call, busy))
    panel.render(ui.column({ gap = 9, flexGrow = 1 }, items))
end

function onOpen(context)
    state = noctalia.state.get("phone") or {}
    opened = true
    linkError = nil
    if type(context) == "string" and context:match("^[Tt][Ee][Ll]:") then
        local number = numbers.fromTel(context)
        target = number or ""
        revision += 1
        if not number then linkError = "Unsupported phone link. Enter the number manually." end
        selectTab("Dialer")
        return
    end
    selectTab(((state.call or {}).id or (state.profile or {}).user) and "Dialer" or "Account")
end

function onClose()
    opened = false
    draft = {}
end

noctalia.state.watch("phone", function(value)
    local previousCall = (state.call or {}).id
    state = value or {}
    if opened and (state.call or {}).stage == "Incoming call" and state.call.id ~= previousCall then
        selectTab("Dialer")
    else
        render()
    end
end)
