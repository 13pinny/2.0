// Test helper: posts real keyboard/mouse events. drive key <code> | click x y | scroll x y dy
import CoreGraphics
import Foundation
let a = CommandLine.arguments
func n(_ i: Int) -> Double { Double(a[i])! }
switch a[1] {
case "key":
    for d in [true, false] {
        let e = CGEvent(keyboardEventSource: nil, virtualKey: CGKeyCode(n(2)), keyDown: d)!
        e.flags = [.maskControl, .maskAlternate]; e.post(tap: .cghidEventTap); usleep(50_000)
    }
    for k in [59, 58] {   // let go of Control and Option
        let e = CGEvent(keyboardEventSource: nil, virtualKey: CGKeyCode(k), keyDown: false)!
        e.type = .flagsChanged; e.flags = []; e.post(tap: .cghidEventTap)
    }
case "click":
    let p = CGPoint(x: n(2), y: n(3))
    for t in [CGEventType.mouseMoved, .leftMouseDown, .leftMouseUp] {
        let e = CGEvent(mouseEventSource: nil, mouseType: t, mouseCursorPosition: p, mouseButton: .left)!
        if t != .mouseMoved { e.setIntegerValueField(.mouseEventClickState, value: 1) }
        e.flags = []; e.post(tap: .cghidEventTap); usleep(50_000)
    }
case "scroll":
    let p = CGPoint(x: n(2), y: n(3))
    CGWarpMouseCursorPosition(p); usleep(300_000)
    let e = CGEvent(scrollWheelEvent2Source: nil, units: .pixel, wheelCount: 1, wheel1: Int32(n(4)), wheel2: 0, wheel3: 0)!
    e.location = p; e.flags = []; e.post(tap: .cghidEventTap)
default: fatalError()
}
usleep(200_000)
