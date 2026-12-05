local function normalize(number, allowDots)
    number = number:gsub("%%(%x%x)", function(hex) return string.char(tonumber(hex, 16)) end)
    number = number:gsub(allowDots and "[ ().%-]" or "[ ()%-]", "")
    if #number <= 256 and number:match("^%+?[%d*#]+$") and number:find("%d") then return number end
    return nil
end

local function fromRecent(target)
    local address = target:match("<([^>]+)>") or target
    address = address:match("^%s*(.-)%s*$")
    local scheme, rest = address:match("^(%a[%w+.-]*):(.*)$")
    if scheme then
        scheme = scheme:lower()
        if scheme ~= "sip" and scheme ~= "sips" and scheme ~= "tel" then return nil end
        address = rest
    end
    local user = address:match("^([^@]+)@") or address
    local number = user:match("^[^;?]+")
    return number and normalize(number)
end

local function fromTel(uri)
    local number = uri:match("^[Tt][Ee][Ll]:(.+)$")
    -- Do not silently drop extensions or phone-context from an external link.
    if not number or #number > 1024 then return nil end
    return normalize(number, true)
end

return { fromRecent = fromRecent, fromTel = fromTel }
