from PIL import Image, ImageDraw

sizes = [16, 32, 48, 64, 128, 256]
images = []

for sz in sizes:
    img = Image.new("RGBA", (sz, sz), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    pad = max(1, sz // 16)
    draw.rounded_rectangle([pad, pad, sz - pad, sz - pad],
                            radius=sz // 5, fill=(59, 130, 246, 255))
    mx, my = sz * 0.25, sz * 0.18
    bx, by = sz * 0.75, sz * 0.82
    draw.rounded_rectangle([mx, my, bx, by], radius=sz // 12,
                            fill=(255, 255, 255, 230))
    lpad, rpad = sz * 0.32, sz * 0.68
    for i, yf in enumerate([0.38, 0.48, 0.58, 0.68]):
        y = sz * yf
        rp = rpad if i != 2 else sz * 0.55
        draw.line([(lpad, y), (rp, y)], fill=(59, 130, 246, 200),
                   width=max(1, sz // 20))
    cx, cy, r = sz * 0.68, sz * 0.30, sz * 0.12
    draw.ellipse([cx - r, cy - r, cx + r, cy + r],
                  outline=(250, 204, 21, 255), width=max(1, sz // 16))
    hx, hy = cx + r * 0.7, cy + r * 0.7
    draw.line([(hx, hy), (hx + r * 0.8, hy + r * 0.8)],
               fill=(250, 204, 21, 255), width=max(1, sz // 14))
    images.append(img)

images[0].save("app_icon.ico", format="ICO",
               sizes=[(s, s) for s in sizes], append_images=images[1:])
print("app_icon.ico created")
