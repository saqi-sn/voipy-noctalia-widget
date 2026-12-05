local numbers = dofile("voipy/recent_number.luau")
local recentNumber = numbers.fromRecent

assert(recentNumber("sip:+15551234567@pbx.example:5060;transport=tcp") == "+15551234567")
assert(recentNumber('"Caller" <SIPS:0123@pbx.example>') == "0123")
assert(recentNumber("sip:*123%23@pbx.example;user=phone") == "*123#")
assert(recentNumber("tel:+1 (555) 123-4567;phone-context=example.org") == "+15551234567")
assert(recentNumber("4321") == "4321")
assert(recentNumber("sip:alice2@pbx.example") == nil)
assert(recentNumber("sip:192.0.2.10") == nil)
assert(recentNumber("Unknown caller") == nil)

local tel = numbers.fromTel
assert(tel("tel:+1-202-555-0142") == "+12025550142")
assert(tel("TEL:%2B1.(202).555.0142") == "+12025550142")
assert(tel("tel:0123") == "0123")
assert(tel("tel:+12025550142;ext=9") == nil)
assert(tel("tel:0123;phone-context=example.org") == nil)
assert(tel("tel:123@example.org") == nil)
assert(tel("tel:123%0A456") == nil)
assert(tel("tel:123?via=456") == nil)
assert(tel("tel:" .. string.rep("5", 257)) == nil)
assert(tel("sip:123@example.org") == nil)
