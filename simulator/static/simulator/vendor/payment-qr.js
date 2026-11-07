/* Local QR rendering. Four-module quiet zone; integer pixels for reliable scanning. */
function renderPaymentQR(canvas, value) {
  if (!canvas || !value) return;
  try {
    const code = qrcode(0, 'M');
    code.addData(value, 'Byte'); code.make();
    const count = code.getModuleCount(), quiet = 4, scale = 8;
    canvas.width = canvas.height = (count + quiet * 2) * scale;
    const ctx = canvas.getContext('2d');
    ctx.fillStyle = '#ffffff'; ctx.fillRect(0, 0, canvas.width, canvas.height);
    ctx.fillStyle = '#000000';
    for (let y = 0; y < count; y++) for (let x = 0; x < count; x++)
      if (code.isDark(y, x)) ctx.fillRect((x + quiet) * scale, (y + quiet) * scale, scale, scale);
    canvas.hidden = false;
  } catch (error) {
    canvas.hidden = true; canvas.style.display = 'none';
    const note = document.createElement('p');
    note.textContent = 'No se pudo mostrar el QR. Usa el botón Copiar dirección.';
    canvas.after(note);
  }
}
