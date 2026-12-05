return function(target)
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
    if not number then return nil end
    number = number:gsub("%%(%x%x)", function(hex) return string.char(tonumber(hex, 16)) end)
    number = number:gsub("[%s()%-]", "")
    if number:match("^%+?[%d*#]+$") and number:find("%d") then return number end
    return nil
end
