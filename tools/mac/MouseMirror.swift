// Mouse Mirror for macOS: repeat your clicks in other Chrome windows.
// Standalone version of tools/mouse_mirror.lua (no Hammerspoon needed). Built by build.sh.
//
// macOS can't click a background window reliably, so each action is replayed by bringing
// the tagged windows forward one after another, then returning to yours. Only actions made
// inside a TAGGED window are mirrored. Clicks made during a replay are queued. Drags and
// clicks with Cmd/Ctrl/Option held are not mirrored.

import AppKit
import ApplicationServices
import Carbon.HIToolbox

// Private but long-standing: the CGWindowID behind an accessibility window.
@_silgen_name("_AXUIElementGetWindow")
func _AXUIElementGetWindow(_ el: AXUIElement, _ id: UnsafeMutablePointer<CGWindowID>) -> AXError

let mark: Int64 = 0x4B4D49          // stamped on our own events so we never mirror them
let settleDelay = 0.08              // after a window comes forward, before acting
let afterDelay = 0.05               // after acting, before the next window
let focusTimeout = 0.6              // give up on a window that won't come forward
let scrollIdle = 0.15               // mirror a scroll once it has paused this long

func later(_ s: Double, _ f: @escaping () -> Void) {
    DispatchQueue.main.asyncAfter(deadline: .now() + s, execute: f)
}

func debug(_ s: String) {
    if ProcessInfo.processInfo.environment["MM_LOG"] != nil { FileHandle.standardError.write(Data((s + "\n").utf8)) }
}

// MARK: windows

func axValue(_ el: AXUIElement, _ name: String) -> CFTypeRef? {
    var v: CFTypeRef?
    return AXUIElementCopyAttributeValue(el, name as CFString, &v) == .success ? v : nil
}

struct Win {
    let id: CGWindowID, pid: pid_t, el: AXUIElement

    init?(_ el: AXUIElement) {
        var id: CGWindowID = 0, pid: pid_t = 0
        guard _AXUIElementGetWindow(el, &id) == .success, id != 0,
              AXUIElementGetPid(el, &pid) == .success else { return nil }
        self.id = id; self.pid = pid; self.el = el
    }

    var title: String { axValue(el, kAXTitleAttribute) as? String ?? "" }
    var isStandard: Bool { axValue(el, kAXSubroleAttribute) as? String == kAXStandardWindowSubrole }

    // nil once the window is closed
    var frame: CGRect? {
        guard let p = axValue(el, kAXPositionAttribute), let s = axValue(el, kAXSizeAttribute),
              CFGetTypeID(p) == AXValueGetTypeID(), CFGetTypeID(s) == AXValueGetTypeID() else { return nil }
        var pt = CGPoint.zero, sz = CGSize.zero
        guard AXValueGetValue(p as! AXValue, .cgPoint, &pt),
              AXValueGetValue(s as! AXValue, .cgSize, &sz) else { return nil }
        return CGRect(origin: pt, size: sz)
    }

    func setFrame(_ r: CGRect, sizeLast: Bool = false) {
        var p = r.origin, s = r.size
        let pos = AXValueCreate(.cgPoint, &p)!, size = AXValueCreate(.cgSize, &s)!
        // position again last: macOS clamps the size to the screen the window is on
        AXUIElementSetAttributeValue(el, kAXPositionAttribute as CFString, pos)
        AXUIElementSetAttributeValue(el, kAXSizeAttribute as CFString, size)
        if !sizeLast { AXUIElementSetAttributeValue(el, kAXPositionAttribute as CFString, pos) }
    }

    func focus() {
        AXUIElementSetAttributeValue(el, kAXMainAttribute as CFString, kCFBooleanTrue)
        AXUIElementPerformAction(el, kAXRaiseAction as CFString)
        if NSWorkspace.shared.frontmostApplication?.processIdentifier != pid {
            AXUIElementSetAttributeValue(AXUIElementCreateApplication(pid),
                                         kAXFrontmostAttribute as CFString, kCFBooleanTrue)
        }
    }

    static func windows(of pid: pid_t) -> [Win] {
        (axValue(AXUIElementCreateApplication(pid), kAXWindowsAttribute) as? [AXUIElement] ?? []).compactMap(Win.init)
    }

    static func focused() -> Win? {
        guard let pid = NSWorkspace.shared.frontmostApplication?.processIdentifier,
              let v = axValue(AXUIElementCreateApplication(pid), kAXFocusedWindowAttribute),
              CFGetTypeID(v) == AXUIElementGetTypeID() else { return nil }
        return Win(v as! AXUIElement)
    }

    // Topmost normal window (or one of our own) at a screen point.
    static func idAt(_ p: CGPoint) -> (id: CGWindowID, pid: pid_t, frame: CGRect)? {
        let opts: CGWindowListOption = [.optionOnScreenOnly, .excludeDesktopElements]
        for w in CGWindowListCopyWindowInfo(opts, kCGNullWindowID) as? [[String: Any]] ?? [] {
            guard let pid = w[kCGWindowOwnerPID as String] as? pid_t,
                  let layer = w[kCGWindowLayer as String] as? Int, layer == 0 || pid == getpid(),
                  (w[kCGWindowAlpha as String] as? Double ?? 1) > 0,
                  let b = w[kCGWindowBounds as String] as? NSDictionary,
                  let r = CGRect(dictionaryRepresentation: b), r.contains(p),
                  let id = w[kCGWindowNumber as String] as? CGWindowID else { continue }
            return (id, pid, r)
        }
        return nil
    }
}

// MARK: mirroring

enum Action { case click, scroll(Int32), paste }
// src: the tagged window you acted in, at `offset` from its top left. nil for paste (every window).
// all: you acted during a replay, so your own window hasn't had it yet either.
struct Job { let action: Action; var src: CGWindowID?; var offset = CGPoint.zero; var all = false }

final class Mirror {
    static let shared = Mirror()
    private(set) var targets: [Win] = []
    private(set) var on = false
    var changed: (String?) -> Void = { _ in }

    private var queue: [Job] = [], busy = false
    private var downAt: CGPoint?, click: Job?, swallowing = false
    private var scrollSum: Int64 = 0, scroll: Job?, scrollTimer: Timer?
    private var tap: CFMachPort?

    // MARK: tagging

    private func prune() { targets.removeAll { $0.frame == nil } }

    func trusted() -> Bool {
        let key = kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String
        if AXIsProcessTrustedWithOptions([key: true] as CFDictionary) { return true }
        changed("Turn on Mouse Mirror in System Settings > Privacy & Security > Accessibility, then try again.")
        return false
    }

    // Chrome can report no windows the first time it's asked, so ask again before giving up.
    func tagChrome(tries: Int = 6) {
        guard trusted() else { return }
        let apps = NSRunningApplication.runningApplications(withBundleIdentifier: "com.google.Chrome")
        let all = apps.flatMap { Win.windows(of: $0.processIdentifier) }
        targets = all.filter(\.isStandard)
        if targets.isEmpty, !apps.isEmpty, tries > 0 {
            debug("no windows yet: " + apps.map { app in
                var v: CFTypeRef?
                let e = AXUIElementCopyAttributeValue(AXUIElementCreateApplication(app.processIdentifier),
                                                      kAXWindowsAttribute as CFString, &v)
                return "pid \(app.processIdentifier) error \(e.rawValue) count \((v as? [AXUIElement])?.count ?? -1)"
            }.joined(separator: ", ") + ", readable \(all.count)")
            return later(0.4) { self.tagChrome(tries: tries - 1) }
        }
        changed(targets.isEmpty ? "No Chrome windows open on this desktop." : "Tagged \(targets.count) Chrome windows.")
    }

    func tagUnderMouse() {
        guard trusted() else { return }
        prune()
        guard let p = CGEvent(source: nil)?.location, let hit = Win.idAt(p), hit.pid != getpid(),
              let w = Win.windows(of: hit.pid).first(where: { $0.id == hit.id })
        else { return changed("No window under the mouse.") }
        if let i = targets.firstIndex(where: { $0.id == w.id }) {
            targets.remove(at: i); changed("Untagged: \(w.title)")
        } else {
            targets.append(w); changed("Tagged: \(w.title)")
        }
    }

    func clear() {
        targets = []
        if on { toggle() }
        changed("Cleared all tags.")
    }

    func refresh() { prune(); changed(nil) }

    func tile() {
        guard trusted() else { return }
        prune()
        guard !targets.isEmpty, let main = NSScreen.main, let primary = NSScreen.screens.first
        else { return changed("Tag some windows first.") }
        // a small gap all round: macOS stretches a window that sits exactly on the Dock's edge
        let v = main.visibleFrame.insetBy(dx: 6, dy: 6), n = targets.count
        let top = primary.frame.maxY - v.maxY         // AppKit is bottom-up, windows are top-down
        let cols = Int(Double(n).squareRoot().rounded(.up)), rows = (n + cols - 1) / cols
        let w = (v.width / CGFloat(cols)).rounded(.down), h = (v.height / CGFloat(rows)).rounded(.down)
        let plan = targets.enumerated().map { i, t in
            (t, CGRect(x: v.minX + CGFloat(i % cols) * w, y: top + CGFloat(i / cols) * h, width: w - 4, height: h - 4))
        }
        changed("Tiling...")
        settle(plan, tries: 6)
    }

    // Windows resize a moment late and can end up a different size, so check and set again.
    private func settle(_ plan: [(Win, CGRect)], tries: Int) {
        let off = plan.filter { t, want in
            guard let f = t.frame else { return false }
            return abs(f.minX - want.minX) > 2 || abs(f.minY - want.minY) > 2
                || abs(f.width - want.width) > 2 || abs(f.height - want.height) > 2
        }
        if tries > 0 {
            off.forEach { t, want in
                debug("window \(t.id) is \(t.frame ?? .zero), want \(want)")
                t.setFrame(want, sizeLast: tries % 2 == 1)
            }
            return later(0.25) { self.settle(plan, tries: tries - 1) }
        }
        let sizes = Set(plan.compactMap { $0.0.frame }.map { "\(Int($0.width))x\(Int($0.height))" })
        changed(off.isEmpty ? "Tiled \(plan.count) windows."
                : sizes.count == 1 ? "Same size, but they overlap: too many windows for this screen."
                : "Some windows are a different size, so clicks may not line up. Try fewer windows.")
    }

    // MARK: on / off

    func toggle() {
        if on {
            on = false
        } else {
            guard trusted() else { return }
            prune()
            guard targets.count > 1 else { return changed("Tag at least two windows first.") }
            guard startTap() else {
                return changed("macOS blocked it. Turn Mouse Mirror off and on again under Accessibility.")
            }
            on = true
        }
        queue = []; click = nil; swallowing = false; scrollSum = 0; scroll = nil; scrollTimer?.invalidate()
        if let tap { CGEvent.tapEnable(tap: tap, enable: on) }
        changed(on ? "Mirroring is ON." : "Mirroring is OFF.")
    }

    func paste() {
        guard trusted() else { return }
        prune()
        guard !targets.isEmpty else { return changed("Tag some windows first.") }
        // wait for the hotkey to be let go, so Ctrl+Option doesn't mix with Cmd+V
        let held = CGEventSource.flagsState(.combinedSessionState)
        if !held.isDisjoint(with: [.maskControl, .maskAlternate, .maskCommand, .maskShift]) {
            return later(0.05) { self.paste() }
        }
        enqueue(Job(action: .paste))
    }

    private func startTap() -> Bool {
        if tap != nil { return true }
        let mask = [CGEventType.leftMouseDown, .leftMouseUp, .scrollWheel]
            .reduce(CGEventMask(0)) { $0 | (1 << CGEventMask($1.rawValue)) }
        tap = CGEvent.tapCreate(tap: .cgSessionEventTap, place: .headInsertEventTap, options: .defaultTap,
                                eventsOfInterest: mask, callback: { _, type, e, _ in
            Mirror.shared.saw(type, e) ? Unmanaged.passUnretained(e) : nil
        }, userInfo: nil)
        guard let tap else { return false }
        CFRunLoopAddSource(CFRunLoopGetMain(), CFMachPortCreateRunLoopSource(nil, tap, 0), .commonModes)
        return true
    }

    // The tagged window under a point, as a job. Runs inside the event tap, so keep it quick.
    private func job(_ a: Action, at p: CGPoint) -> Job? {
        guard let hit = Win.idAt(p), targets.contains(where: { $0.id == hit.id }) else { return nil }
        return Job(action: a, src: hit.id, offset: CGPoint(x: p.x - hit.frame.minX, y: p.y - hit.frame.minY), all: busy)
    }

    // Returns false to hold an event back. That happens only during a replay, when windows are
    // moving in front of each other: the action is queued and then done in every window instead.
    private func saw(_ type: CGEventType, _ e: CGEvent) -> Bool {
        if type == .tapDisabledByTimeout || type == .tapDisabledByUserInput {
            if on, let tap { CGEvent.tapEnable(tap: tap, enable: true) }
            return true
        }
        guard on, e.getIntegerValueField(.eventSourceUserData) != mark else { return true }
        let p = e.location
        switch type {
        case .leftMouseDown:
            click = nil; swallowing = false; downAt = p
            guard e.flags.isDisjoint(with: [.maskCommand, .maskControl, .maskAlternate]),
                  let j = job(.click, at: p) else { return true }
            if j.all { swallowing = true }
            // Chrome uses the first click on an inactive window only to bring it forward
            else if Win.focused()?.id != j.src {
                later(0) { self.changed("That click only brought the window forward. Click again.") }
                return true
            }
            click = j
            return !swallowing
        case .leftMouseUp:
            let held = swallowing
            if let j = click, let d = downAt, abs(d.x - p.x) < 5, abs(d.y - p.y) < 5 { enqueue(j) }
            click = nil; swallowing = false
            return !held
        case .scrollWheel:
            if scroll == nil {
                guard let j = job(.scroll(0), at: p) else { return true }
                scroll = j
            }
            scrollSum += e.getIntegerValueField(.scrollWheelEventPointDeltaAxis1)
            scrollTimer?.invalidate()
            scrollTimer = Timer.scheduledTimer(withTimeInterval: scrollIdle, repeats: false) { [self] _ in
                if on, let j = scroll, scrollSum != 0 {
                    enqueue(Job(action: .scroll(Int32(clamping: scrollSum)), src: j.src, offset: j.offset, all: j.all))
                }
                scrollSum = 0; scroll = nil
            }
            return !(scroll?.all ?? false)
        default: return true
        }
    }

    // MARK: replay

    private func enqueue(_ j: Job) {
        queue.append(j)
        if !busy { busy = true; later(0.01) { self.runNext() } }
    }

    private func runNext() {
        guard !queue.isEmpty else { busy = false; return }
        let job = queue.removeFirst()
        prune()
        let isPaste = job.src == nil
        let home = CGEvent(source: nil)?.location ?? .zero
        let src = isPaste ? Win.focused() : targets.first { $0.id == job.src }
        if !isPaste && src == nil { return runNext() }      // that window was closed or untagged
        let wins = isPaste || job.all ? targets : targets.filter { $0.id != job.src }
        step(job, wins, allowed: { isPaste || self.on }) {
            src?.focus()
            if !isPaste { self.moveMouse(home) }
            later(afterDelay) { self.runNext() }
        }
    }

    private func step(_ job: Job, _ wins: [Win],
                      allowed: @escaping () -> Bool, done: @escaping () -> Void) {
        guard let w = wins.first, allowed() else { return done() }
        let next = { later(afterDelay) { self.step(job, Array(wins.dropFirst()), allowed: allowed, done: done) } }
        w.focus()
        let deadline = Date().addingTimeInterval(focusTimeout)
        func attempt() {
            guard allowed(), let f = w.frame else { return next() }
            let p = CGPoint(x: f.minX + job.offset.x, y: f.minY + job.offset.y)
            // never act unless the intended window is in front, and is what's under the point
            let ready = Win.focused()?.id == w.id && (job.src == nil || Win.idAt(p)?.id == w.id)
            if ready { act(job.action, p); return next() }
            if Date() < deadline { return later(0.02, attempt) }
            debug("skipped window \(w.id): focused=\(Win.focused()?.id ?? 0) at point=\(Win.idAt(p)?.id ?? 0)")
            next()
        }
        later(settleDelay, attempt)
    }

    private func moveMouse(_ p: CGPoint) {
        CGWarpMouseCursorPosition(p)
        CGAssociateMouseAndMouseCursorPosition(1)     // skip the freeze that follows a warp
    }

    private func post(_ e: CGEvent?, flags: CGEventFlags = []) {
        guard let e else { return }
        e.flags = flags
        e.setIntegerValueField(.eventSourceUserData, value: mark)
        e.post(tap: .cghidEventTap)
    }

    private func act(_ a: Action, _ p: CGPoint) {
        switch a {
        case .click:
            for t in [CGEventType.leftMouseDown, .leftMouseUp] {
                let e = CGEvent(mouseEventSource: nil, mouseType: t, mouseCursorPosition: p, mouseButton: .left)
                e?.setIntegerValueField(.mouseEventClickState, value: 1)
                post(e)
            }
        case .scroll(let dy):
            moveMouse(p)
            let e = CGEvent(scrollWheelEvent2Source: nil, units: .pixel, wheelCount: 1, wheel1: dy, wheel2: 0, wheel3: 0)
            e?.location = p
            post(e)
        case .paste:
            for down in [true, false] {
                post(CGEvent(keyboardEventSource: nil, virtualKey: CGKeyCode(kVK_ANSI_V), keyDown: down), flags: .maskCommand)
            }
        }
    }
}

// MARK: app

final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate {
    private let m = Mirror.shared
    private var panel: NSPanel!
    private var toggleButton: NSButton!
    private let status = NSTextField(wrappingLabelWithString: "")
    private let list = NSTextField(wrappingLabelWithString: "")

    private lazy var hotkeys: [(Int, () -> Void)] = [
        (kVK_ANSI_A, { [unowned self] in m.tagChrome() }), (kVK_ANSI_T, m.tagUnderMouse), (kVK_ANSI_G, m.tile),
        (kVK_ANSI_M, m.toggle), (kVK_ANSI_V, m.paste), (kVK_ANSI_C, m.clear),
        (kVK_ANSI_L, { [unowned self] in m.refresh(); panel.orderFrontRegardless() }),
    ]

    func applicationDidFinishLaunching(_ n: Notification) {
        AXUIElementSetMessagingTimeout(AXUIElementCreateSystemWide(), 3)
        buildMenu(); buildPanel(); registerHotkeys()
        m.changed = { [unowned self] in render($0) }
        if !NSRunningApplication.runningApplications(withBundleIdentifier: "org.hammerspoon.Hammerspoon").isEmpty {
            render("Quit Hammerspoon first, or every click will be mirrored twice.")
        } else {
            render("Open your Chrome windows, then press 1, 2, 3.")
        }
        _ = m.trusted()
    }

    func applicationShouldHandleReopen(_ a: NSApplication, hasVisibleWindows: Bool) -> Bool {
        panel.orderFrontRegardless(); return true
    }
    // Closing the window quits, so it can never keep mirroring out of sight.
    func windowWillClose(_ n: Notification) { NSApp.terminate(nil) }

    private func buildMenu() {
        let bar = NSMenu(), item = NSMenuItem(), menu = NSMenu()
        menu.addItem(withTitle: "Quit Mouse Mirror", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        item.submenu = menu; bar.addItem(item); NSApp.mainMenu = bar
    }

    private func button(_ title: String, _ action: Selector) -> NSButton {
        let b = NSButton(title: title, target: self, action: action)
        b.controlSize = .large; b.bezelStyle = .rounded
        b.widthAnchor.constraint(equalToConstant: 280).isActive = true
        return b
    }

    private func buildPanel() {
        // non-activating: pressing a button leaves Chrome as the active app
        panel = NSPanel(contentRect: .zero, styleMask: [.titled, .closable, .miniaturizable, .nonactivatingPanel],
                        backing: .buffered, defer: false)
        panel.title = "Mouse Mirror"
        panel.level = .floating
        panel.hidesOnDeactivate = false
        panel.becomesKeyOnlyIfNeeded = true
        panel.isReleasedWhenClosed = false
        panel.delegate = self

        toggleButton = button("", #selector(toggle))
        for f in [status, list] { f.preferredMaxLayoutWidth = 280 }
        list.font = .systemFont(ofSize: 11); list.textColor = .secondaryLabelColor
        let hint = NSTextField(wrappingLabelWithString:
            "Shortcuts: hold Control+Option and press the letter.\nT tags or untags the window under the mouse.\nTurn mirroring off before any payment page.")
        hint.font = .systemFont(ofSize: 11); hint.textColor = .secondaryLabelColor
        hint.preferredMaxLayoutWidth = 280

        let stack = NSStackView(views: [
            button("1. Tag all Chrome windows (A)", #selector(tag)),
            button("2. Tile them (G)", #selector(tile)),
            toggleButton, status,
            button("Paste into every window (V)", #selector(paste)),
            button("Clear tags (C)", #selector(clear)),
            list, hint])
        stack.orientation = .vertical; stack.alignment = .leading; stack.spacing = 8
        stack.edgeInsets = NSEdgeInsets(top: 14, left: 14, bottom: 14, right: 14)
        panel.contentView = stack
        render(nil)
        if let s = NSScreen.main?.visibleFrame {
            panel.setFrameTopLeftPoint(NSPoint(x: s.maxX - panel.frame.width - 16, y: s.maxY - 16))
        }
        panel.orderFrontRegardless()
    }

    private func render(_ msg: String?) {
        toggleButton.title = m.on ? "Mirroring is ON: click to stop (M)" : "3. Start mirroring (M)"
        toggleButton.bezelColor = m.on ? .systemRed : .controlAccentColor
        if let msg { status.stringValue = msg }
        let names = m.targets.prefix(12).map { "• " + String($0.title.prefix(42)) }
        list.stringValue = m.targets.isEmpty ? "No windows tagged." : "\(m.targets.count) tagged:\n" + names.joined(separator: "\n")
        // grow downward, keeping the top edge in place
        let top = NSPoint(x: panel.frame.minX, y: panel.frame.maxY)
        panel.setContentSize(panel.contentView!.fittingSize)
        panel.setFrameTopLeftPoint(top)
        debug("on=\(m.on) tagged=\(m.targets.count) \(msg ?? "")")
    }

    @objc private func tag() { m.tagChrome() }
    @objc private func tile() { m.tile() }
    @objc private func toggle() { m.toggle() }
    @objc private func paste() { m.paste() }
    @objc private func clear() { m.clear() }

    private func registerHotkeys() {
        var spec = EventTypeSpec(eventClass: OSType(kEventClassKeyboard), eventKind: UInt32(kEventHotKeyPressed))
        InstallEventHandler(GetApplicationEventTarget(), { _, e, me in
            var id = EventHotKeyID()
            GetEventParameter(e, EventParamName(kEventParamDirectObject), EventParamType(typeEventHotKeyID),
                              nil, MemoryLayout<EventHotKeyID>.size, nil, &id)
            Unmanaged<AppDelegate>.fromOpaque(me!).takeUnretainedValue().hotkeys[Int(id.id)].1()
            return noErr
        }, 1, &spec, Unmanaged.passUnretained(self).toOpaque(), nil)
        for (i, k) in hotkeys.enumerated() {
            var ref: EventHotKeyRef?
            RegisterEventHotKey(UInt32(k.0), UInt32(controlKey | optionKey),
                                EventHotKeyID(signature: 0x4D4D_4952, id: UInt32(i)), GetApplicationEventTarget(), 0, &ref)
        }
    }
}

@main
enum Main {
    static let delegate = AppDelegate()
    static func main() {
        let app = NSApplication.shared
        app.setActivationPolicy(.regular)
        app.delegate = delegate
        app.run()
    }
}
