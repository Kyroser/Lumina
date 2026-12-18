/* Lumina dashboard — client-side decryption (WebCrypto).
 *
 * Envelope format written by bot/dashboard.py (python):
 *   { v: 1, kdf: "PBKDF2-SHA256", iterations: N,
 *     salt: base64(16 bytes), iv: base64(12 bytes), ciphertext: base64(...) }
 *
 * Browser side:
 *   passphrase --PBKDF2(SHA-256, salt, iterations, 256 bits)--> key
 *   ciphertext --AES-256-GCM(iv)--> JSON payload
 *
 * The passphrase never leaves this browser and is never stored persistently.
 */
(function (global) {
  'use strict';

  function b64ToBytes(b64) {
    var binary = global.atob(String(b64 || ''));
    var bytes = new Uint8Array(binary.length);
    for (var i = 0; i < binary.length; i += 1) {
      bytes[i] = binary.charCodeAt(i);
    }
    return bytes;
  }

  function isSupported() {
    return !!(global.crypto && global.crypto.subtle && global.TextEncoder && global.TextDecoder && global.atob);
  }

  /**
   * Decrypt an encrypted bundle envelope with the user's passphrase.
   * Resolves to the parsed payload object; rejects with an Error.
   */
  async function decryptBundle(envelope, passphrase) {
    if (!isSupported()) {
      throw new Error('مرورگر از WebCrypto پشتیبانی نمی‌کند یا صفحه در بستر امن (https) باز نشده است.');
    }
    if (!envelope || typeof envelope !== 'object') {
      throw new Error('فایل بستهٔ داده معتبر نیست.');
    }
    if (Number(envelope.v) !== 1 || envelope.kdf !== 'PBKDF2-SHA256') {
      throw new Error('نسخه یا روش رمزگذاری بسته پشتیبانی نمی‌شود.');
    }
    var iterations = Number(envelope.iterations);
    if (!iterations || iterations < 10000) {
      throw new Error('تعداد تکرارهای PBKDF2 در بسته نامعتبر است.');
    }
    var encoder = new TextEncoder();
    var keyMaterial = await global.crypto.subtle.importKey(
      'raw',
      encoder.encode(String(passphrase)),
      'PBKDF2',
      false,
      ['deriveKey']
    );
    var salt = b64ToBytes(envelope.salt);
    var iv = b64ToBytes(envelope.iv);
    var ciphertext = b64ToBytes(envelope.ciphertext);
    var key = await global.crypto.subtle.deriveKey(
      {
        name: 'PBKDF2',
        salt: salt,
        iterations: iterations,
        hash: 'SHA-256'
      },
      keyMaterial,
      { name: 'AES-GCM', length: 256 },
      false,
      ['decrypt']
    );
    var plainBuffer = await global.crypto.subtle.decrypt(
      { name: 'AES-GCM', iv: iv },
      key,
      ciphertext
    );
    var text = new TextDecoder().decode(plainBuffer);
    var payload = JSON.parse(text);
    if (!payload || typeof payload !== 'object') {
      throw new Error('محتوای بستهٔ داده معتبر نیست.');
    }
    return payload;
  }

  global.LuminaCrypto = {
    isSupported: isSupported,
    b64ToBytes: b64ToBytes,
    decryptBundle: decryptBundle
  };
})(window);
