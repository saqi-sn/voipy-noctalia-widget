local directory = noctalia.pluginDataDir()
local mailbox = directory and (directory .. "/request-" .. tostring(noctalia.nowMs()) .. ".json")
local pending = nil
local sequence = 0
local startedAt = noctalia.nowMs()
local lastSeen = nil
noctalia.setUpdateInterval(1000)
local snapshot = { status = "Starting Voipy…", available = false }

local function publish()
    snapshot.pending = pending ~= nil
    noctalia.state.set("phone", snapshot)
end

local function fail(message)
    snapshot.detail = message
    publish()
end

local function request(value)
    if not snapshot.available or pending or type(value) ~= "table" then return end
    noctalia.state.set("request", false)
    sequence += 1
    value.id = tostring(sequence)
    local data = noctalia.json.encode(value)
    if not data or not noctalia.writeFile(mailbox .. ".tmp", data) then
        fail("Could not send request to Baresip.")
        return
    end
    if not noctalia.renameFile(mailbox .. ".tmp", mailbox) then
        noctalia.removeFile(mailbox .. ".tmp")
        fail("Could not send request to Baresip.")
        return
    end
    pending = { id = value.id, time = noctalia.nowMs() }
    publish()
end

function update()
    local now = noctalia.nowMs()
    if snapshot.available and lastSeen and now - lastSeen > 12000 then
        pending = nil
        noctalia.removeFile(mailbox)
        snapshot.available = false
        snapshot.status = "Voipy unavailable"
        snapshot.call = {}
        fail("The Baresip helper stopped responding. Reload the plugin to restart it.")
    elseif pending and now - pending.time > 12000 then
        pending = nil
        noctalia.removeFile(mailbox)
        fail("Baresip did not respond. Try again or reload the plugin.")
    elseif not snapshot.available and snapshot.status == "Starting Voipy…" and noctalia.nowMs() - startedAt > 12000 then
        snapshot.status = "Voipy unavailable"
        fail("The Baresip helper did not start. Check the dependencies.")
    end
end

local function quote(value)
    return "'" .. string.gsub(value, "'", "'\\''") .. "'"
end

publish()
noctalia.state.watch("request", request)
if not mailbox or not noctalia.commandExists("python3") then
    snapshot.status = "Voipy unavailable"
    fail("Voipy needs Python 3 and a writable plugin data directory.")
else
    local command = "exec python3 -B " .. quote(noctalia.pluginDir() .. "/bridge.py") .. " "
        .. quote(directory) .. " " .. quote(mailbox)
    local previousCall = nil
    local previousLine = nil
    if not noctalia.runStream(command, function(line)
        local state = noctalia.json.decode(line)
        if type(state) ~= "table" or not state.status then return end
        lastSeen = noctalia.nowMs()
        if snapshot.available and line == previousLine then return end
        previousLine = line
        if pending and state.ack == pending.id then pending = nil end
        local call = state.call or {}
        if call.stage == "Incoming call" and previousCall ~= call.id then
            noctalia.notify("Incoming SIP call", call.target or "Unknown caller")
        end
        previousCall = call.id
        snapshot = state
        snapshot.available = true
        publish()
    end) then
        snapshot.status = "Voipy unavailable"
        fail("Could not launch the Baresip helper.")
    end
end
