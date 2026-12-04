from pathlib import Path
from PIL import Image, ImageDraw


def create_icon(output_path: Path):
    """Render a multi-resolution System Monitor application icon (.ico)."""
    size = 256
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Rounded dark navy background
    draw.rounded_rectangle(
        (12, 12, size - 12, size - 12),
        radius=52,
        fill=(11, 18, 36, 255),
        outline=(44, 72, 118, 255),
        width=6,
    )

    # Subtle inner grid lines
    for y in (84, 128, 172):
        draw.line((34, y, size - 34, y), fill=(30, 48, 82, 180), width=3)

    # Telemetry pulse waveform (glow + crisp foreground line)
    points = [
        (36, 146),
        (78, 146),
        (98, 102),
        (120, 182),
        (146, 72),
        (168, 158),
        (186, 126),
        (220, 126),
    ]
    draw.line(points, fill=(73, 215, 160, 95), width=22, joint="curve")
    draw.line(points, fill=(109, 168, 255, 255), width=12, joint="curve")

    # Highlight node dot
    cx, cy = 146, 72
    draw.ellipse((cx - 10, cy - 10, cx + 10, cy + 10), fill=(73, 215, 160, 255))

    output_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(
        output_path,
        format="ICO",
        sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
    )


if __name__ == "__main__":
    target = Path(__file__).resolve().parent / "app.ico"
    create_icon(target)
    print(f"Generated {target}")
