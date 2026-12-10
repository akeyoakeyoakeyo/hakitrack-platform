// Client-side image compression for 3G: longest side <= 1600px, JPEG q=0.8. PDFs and small images pass through.
async function compressImage(file, maxSide = 1600, quality = 0.8) {
  if (!file.type.startsWith("image/") || file.type === "image/gif") return { file, note: `${(file.size / 1024).toFixed(0)} KB` };
  try {
    const bmp = await createImageBitmap(file);
    const scale = Math.min(1, maxSide / Math.max(bmp.width, bmp.height));
    const canvas = document.createElement("canvas");
    canvas.width = Math.round(bmp.width * scale); canvas.height = Math.round(bmp.height * scale);
    canvas.getContext("2d").drawImage(bmp, 0, 0, canvas.width, canvas.height);
    const blob = await new Promise(res => canvas.toBlob(res, "image/jpeg", quality));
    if (!blob || blob.size >= file.size) return { file, note: `${(file.size / 1024).toFixed(0)} KB` };
    const out = new File([blob], file.name.replace(/\.\w+$/, "") + ".jpg", { type: "image/jpeg" });
    return { file: out, note: `${(file.size / 1024).toFixed(0)} KB -> ${(out.size / 1024).toFixed(0)} KB` };
  } catch (e) { return { file, note: `${(file.size / 1024).toFixed(0)} KB` }; }
}
