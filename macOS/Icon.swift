// Build the app icon at every native macOS scale, without third-party assets.
import AppKit

func draw(_ pixels: Int, url: URL) throws {
    let image = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: pixels, pixelsHigh: pixels,
        bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false,
        colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
    let context = NSGraphicsContext(bitmapImageRep: image)!
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.current = context
    let cg = context.cgContext
    cg.scaleBy(x: CGFloat(pixels)/1024, y: CGFloat(pixels)/1024)
    let tile = NSBezierPath(roundedRect: NSRect(x: 100, y: 100, width: 824, height: 824),
                            xRadius: 185, yRadius: 185)
    cg.saveGState()
    cg.setShadow(offset: CGSize(width: 0, height: -12), blur: 24,
                 color: NSColor.black.withAlphaComponent(0.28).cgColor)
    NSColor.black.setFill()
    tile.fill()
    cg.restoreGState()
    NSGradient(starting: NSColor(srgbRed: 0.44, green: 0.41, blue: 1, alpha: 1),
               ending: NSColor(srgbRed: 0.105, green: 0.10, blue: 0.44, alpha: 1))!.draw(in: tile, angle: -65)
    tile.lineWidth = 5
    NSColor.white.withAlphaComponent(0.25).setStroke()
    tile.stroke()

    // Three lozenges echo the stacked sheets in the menu bar.
    for (y, color) in [(380, NSColor(srgbRed: 0.20, green: 0.94, blue: 0.84, alpha: 1)),
                       (512, NSColor(srgbRed: 0.57, green: 0.77, blue: 1, alpha: 1)), (644, NSColor.white)] {
        cg.saveGState()
        cg.translateBy(x: 512, y: CGFloat(y))
        cg.scaleBy(x: 1, y: 0.53)
        cg.rotate(by: .pi / 4)
        let paper = NSBezierPath(roundedRect: NSRect(x: -202, y: -202, width: 404, height: 404),
                                 xRadius: 54, yRadius: 54)
        cg.setShadow(offset: CGSize(width: 0, height: -10), blur: 16,
                     color: NSColor.black.withAlphaComponent(0.22).cgColor)
        color.setFill()
        paper.fill()
        cg.restoreGState()
    }
    NSGraphicsContext.restoreGraphicsState()
    try image.representation(using: .png, properties: [:])!.write(to: url)
}
let root = URL(fileURLWithPath: CommandLine.arguments[1])
for size in [16, 32, 128, 256, 512] {
    for scale in [1, 2] {
        let suffix = scale == 1 ? "" : "@2x"
        try draw(size * scale, url: root.appendingPathComponent("icon_\(size)x\(size)\(suffix).png"))
    }
}
