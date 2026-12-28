-- mouse_mirror.lua: repeat your clicks in other Chrome windows (macOS, Hammerspoon)
-- The Windows version is mouse_mirror.ahk.
--
-- Install: put this file in ~/.hammerspoon/ and add this line to ~/.hammerspoon/init.lua:
--   mouseMirror = require("mouse_mirror")
-- Then reload Hammerspoon and allow it under Privacy & Security > Accessibility.
--
-- Hotkeys (Control+Option+letter):
--   A  tag every Chrome window on this desktop
--   T  tag/untag the window under the mouse
--   G  tile the tagged windows at the same size
--   L  list tagged windows        C  clear them
--   M  mirroring ON/OFF (starts OFF; OFF also drops anything still queued)
--   V  paste the clipboard into every tagged window (click the field first)
--
-- macOS can't click a background window reliably, so each click is replayed by
-- bringing the tagged windows forward one after another, then returning to yours.
-- Only actions made inside a TAGGED window are mirrored. Clicks made during a
-- replay are queued. Drags and clicks with Cmd/Ctrl/Option held are not mirrored.

local M = {}
local MARK = 0x4B4D49        -- stamped on our own events so we never mirror them
local FOCUS_DELAY = 0.08     -- seconds between bringing a window forward and acting
local AFTER_DELAY = 0.05     -- seconds between acting and moving to the next window
local SCROLL_IDLE = 0.15     -- mirror a scroll once it has paused this long
local SCROLL_SIGN = 1        -- set to -1 if mirrored scrolling goes the wrong way

local ev = hs.eventtap.event
local types, props = ev.types, ev.properties
local targets = {}           -- window ids, in tag order
local queue, busy, on = {}, false, false
local downAt, scrollSum, scrollAt = nil, 0, nil

local function say(msg) hs.alert.closeAll(); hs.alert.show(msg, 1.5) end

local function indexOf(id)
  for i, t in ipairs(targets) do if t == id then return i end end
end

-- Tagged windows that still exist; closed ones are dropped.
local function liveTargets()
  local wins, ids = {}, {}
  for _, id in ipairs(targets) do
    local w = hs.window.get(id)
    if w then wins[#wins + 1] = w; ids[#ids + 1] = id end
  end
  targets = ids
  return wins
end

local function inside(p, f)
  return p.x >= f.x and p.x < f.x + f.w and p.y >= f.y and p.y < f.y + f.h
end

local function windowAt(p)
  for _, w in ipairs(hs.window.orderedWindows()) do
    if inside(p, w:frame()) then return w end
  end
end

local function post(e) e:setProperty(props.eventSourceUserData, MARK); e:post() end

local function act(job, p)
  if job.kind == "click" then
    post(ev.newMouseEvent(types.leftMouseDown, p))
    post(ev.newMouseEvent(types.leftMouseUp, p))
  elseif job.kind == "scroll" then
    hs.mouse.absolutePosition(p)
    post(ev.newScrollEvent({0, job.dy * SCROLL_SIGN}, {}, "pixel"))
  elseif job.kind == "paste" then
    post(ev.newKeyEvent({"cmd"}, "v", true))
    post(ev.newKeyEvent({"cmd"}, "v", false))
  end
end

local runNext

local function runJob(job)
  local src = job.point and windowAt(job.point) or hs.window.focusedWindow()
  if not src or not indexOf(src:id()) then return runNext() end
  local sf, home = src:frame(), hs.mouse.absolutePosition()
  local wins = {}
  for _, w in ipairs(liveTargets()) do
    if w:id() ~= src:id() or job.kind == "paste" then wins[#wins + 1] = w end
  end

  local i = 0
  local function step()
    i = i + 1
    local w = wins[i]
    if not w or (not on and job.kind ~= "paste") then
      src:focus()
      hs.mouse.absolutePosition(home)
      return hs.timer.doAfter(AFTER_DELAY, runNext)
    end
    w:focus()
    hs.timer.doAfter(FOCUS_DELAY, function()
      local f, p = w:frame(), nil
      if job.point then
        p = {x = f.x + job.point.x - sf.x, y = f.y + job.point.y - sf.y}
      end
      local allowed = on or job.kind == "paste"
      local front = hs.window.focusedWindow()
      -- never act unless the intended window really came forward
      if allowed and front and front:id() == w:id() and (not p or inside(p, f)) then
        act(job, p)
      end
      hs.timer.doAfter(AFTER_DELAY, step)
    end)
  end
  step()
end

runNext = function()
  local job = table.remove(queue, 1)
  busy = job ~= nil
  if job then runJob(job) end
end

local function enqueue(job)
  queue[#queue + 1] = job
  if not busy then busy = true; hs.timer.doAfter(0.01, runNext) end
end

M.scrollTimer = hs.timer.delayed.new(SCROLL_IDLE, function()
  if on and scrollAt and scrollSum ~= 0 then
    enqueue({kind = "scroll", point = scrollAt, dy = scrollSum})
  end
  scrollSum, scrollAt = 0, nil
end)

M.tap = hs.eventtap.new({types.leftMouseDown, types.leftMouseUp, types.scrollWheel}, function(e)
  if not on or e:getProperty(props.eventSourceUserData) == MARK then return false end
  local t, p = e:getType(), e:location()
  if t == types.leftMouseDown then
    local f = e:getFlags()
    downAt = not (f.cmd or f.ctrl or f.alt) and p or nil
  elseif t == types.leftMouseUp then
    if downAt and math.abs(p.x - downAt.x) < 5 and math.abs(p.y - downAt.y) < 5 then
      enqueue({kind = "click", point = downAt})
    end
    downAt = nil
  else
    scrollSum = scrollSum + e:getProperty(props.scrollWheelEventPointDeltaAxis1)
    scrollAt = scrollAt or p
    M.scrollTimer:start()
  end
  return false
end)

local function bind(key, fn) hs.hotkey.bind({"ctrl", "alt"}, key, fn) end

bind("a", function()
  targets = {}
  for _, app in ipairs(hs.application.applicationsForBundleID("com.google.Chrome")) do
    for _, w in ipairs(app:allWindows()) do
      if w:isStandard() then targets[#targets + 1] = w:id() end
    end
  end
  say("Tagged " .. #targets .. " Chrome windows")
end)

bind("t", function()
  local w = windowAt(hs.mouse.absolutePosition())
  if not w then return say("No window under the mouse") end
  local i = indexOf(w:id())
  if i then table.remove(targets, i) else targets[#targets + 1] = w:id() end
  say((i and "Untagged: " or "Tagged: ") .. w:title() .. "\n" .. #targets .. " tagged")
end)

bind("g", function()
  local wins = liveTargets()
  if #wins == 0 then return say("No windows tagged") end
  local s = hs.screen.mainScreen():frame()
  local cols = math.ceil(math.sqrt(#wins))
  local rows = math.ceil(#wins / cols)
  local w, h = math.floor(s.w / cols), math.floor(s.h / rows)
  for i, win in ipairs(wins) do
    local c, r = (i - 1) % cols, (i - 1) // cols
    win:setFrame({x = s.x + c * w, y = s.y + r * h, w = w, h = h}, 0)
  end
  -- Chrome has a minimum window width, so a big grid can overlap
  say("Tiled " .. #wins .. " windows")
end)

bind("l", function()
  local names = {}
  for _, w in ipairs(liveTargets()) do names[#names + 1] = w:title() end
  hs.alert.closeAll()
  hs.alert.show(#names > 0 and table.concat(names, "\n") or "No windows tagged", 4)
end)

bind("c", function() targets = {}; say("Cleared all tags") end)

bind("m", function()
  if not on and not hs.accessibilityState(true) then
    return say("Allow Hammerspoon under Privacy & Security > Accessibility")
  end
  on = not on
  queue, downAt, scrollSum, scrollAt = {}, nil, 0, nil
  if on then M.tap:start() else M.tap:stop() end
  say(on and ("Mirroring ON (" .. #liveTargets() .. " windows)") or "Mirroring OFF")
end)

-- On key release, so the held Control+Option doesn't mix with Cmd+V.
hs.hotkey.bind({"ctrl", "alt"}, "v", nil, function()
  hs.timer.doAfter(0.3, function() enqueue({kind = "paste"}) end)
end)

say("Mouse mirror loaded (OFF)")
return M
