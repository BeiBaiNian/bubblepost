/* BubblePost local QR renderer: QR Model 2, version 10, EC level L, mask 0.
 * No network requests, third-party code, persistence or logging.
 */
(function () {
  'use strict';
  const VERSION = 10;
  const SIZE = VERSION * 4 + 17;
  const DATA_CODEWORDS = 274;
  const EC_CODEWORDS = 18;
  const MAX_BYTES = 271;
  const EXP = new Uint8Array(512);
  const LOG = new Uint8Array(256);
  let x = 1;
  for (let i = 0; i < 255; i += 1) {
    EXP[i] = x;
    LOG[x] = i;
    x <<= 1;
    if (x & 0x100) x ^= 0x11d;
  }
  for (let i = 255; i < 512; i += 1) EXP[i] = EXP[i - 255];

  function multiply(a, b) {
    if (!a || !b) return 0;
    return EXP[LOG[a] + LOG[b]];
  }

  function generatorPolynomial() {
    let generator = [1];
    for (let i = 0; i < EC_CODEWORDS; i += 1) {
      const next = new Array(generator.length + 1).fill(0);
      for (let j = 0; j < generator.length; j += 1) {
        next[j] ^= generator[j];
        next[j + 1] ^= multiply(generator[j], EXP[i]);
      }
      generator = next;
    }
    return generator;
  }

  function errorCorrection(bytes, generator) {
    const result = new Uint8Array(EC_CODEWORDS);
    bytes.forEach(function (value) {
      const factor = value ^ result[0];
      result.copyWithin(0, 1);
      result[EC_CODEWORDS - 1] = 0;
      if (!factor) return;
      for (let i = 0; i < EC_CODEWORDS; i += 1) {
        result[i] ^= multiply(generator[i + 1], factor);
      }
    });
    return result;
  }

  function dataCodewords(text) {
    const bytes = new TextEncoder().encode(text);
    if (bytes.length > MAX_BYTES) throw new Error('二维码内容超过本地渲染器容量');
    const bits = [];
    function append(value, length) {
      for (let i = length - 1; i >= 0; i -= 1) bits.push((value >>> i) & 1);
    }
    append(4, 4); // Byte mode
    append(bytes.length, 16); // Versions 10–26 use a 16-bit byte count.
    bytes.forEach(function (value) { append(value, 8); });
    const capacity = DATA_CODEWORDS * 8;
    append(0, Math.min(4, capacity - bits.length));
    while (bits.length % 8) bits.push(0);
    const output = [];
    for (let i = 0; i < bits.length; i += 8) {
      let value = 0;
      for (let j = 0; j < 8; j += 1) value = (value << 1) | bits[i + j];
      output.push(value);
    }
    const pads = [0xec, 0x11];
    for (let i = 0; output.length < DATA_CODEWORDS; i += 1) output.push(pads[i % 2]);
    return output;
  }

  function finalCodewords(text) {
    const data = dataCodewords(text);
    const lengths = [68, 68, 69, 69];
    const blocks = [];
    let offset = 0;
    lengths.forEach(function (length) {
      blocks.push(data.slice(offset, offset + length));
      offset += length;
    });
    const generator = generatorPolynomial();
    const corrections = blocks.map(function (block) {
      return Array.from(errorCorrection(block, generator));
    });
    const output = [];
    for (let i = 0; i < 69; i += 1) {
      blocks.forEach(function (block) { if (i < block.length) output.push(block[i]); });
    }
    for (let i = 0; i < EC_CODEWORDS; i += 1) {
      corrections.forEach(function (block) { output.push(block[i]); });
    }
    return output;
  }

  function bch(value, polynomial, degree, shift) {
    let remainder = value << shift;
    function bitLength(number) { return number ? 32 - Math.clz32(number) : 0; }
    while (bitLength(remainder) >= degree + 1) {
      remainder ^= polynomial << (bitLength(remainder) - degree - 1);
    }
    return remainder;
  }

  function createMatrix(text) {
    const modules = Array.from({ length: SIZE }, function () {
      return new Array(SIZE).fill(null);
    });
    function finder(top, left) {
      for (let r = -1; r <= 7; r += 1) {
        for (let c = -1; c <= 7; c += 1) {
          const row = top + r;
          const col = left + c;
          if (row < 0 || row >= SIZE || col < 0 || col >= SIZE) continue;
          modules[row][col] = (
            (r >= 0 && r <= 6 && (c === 0 || c === 6)) ||
            (c >= 0 && c <= 6 && (r === 0 || r === 6)) ||
            (r >= 2 && r <= 4 && c >= 2 && c <= 4)
          );
        }
      }
    }
    finder(0, 0);
    finder(0, SIZE - 7);
    finder(SIZE - 7, 0);
    const alignment = [6, 28, 50];
    alignment.forEach(function (row) {
      alignment.forEach(function (col) {
        if (modules[row][col] !== null) return;
        for (let r = -2; r <= 2; r += 1) {
          for (let c = -2; c <= 2; c += 1) {
            modules[row + r][col + c] = Math.max(Math.abs(r), Math.abs(c)) !== 1;
          }
        }
      });
    });
    for (let i = 8; i < SIZE - 8; i += 1) {
      if (modules[6][i] === null) modules[6][i] = i % 2 === 0;
      if (modules[i][6] === null) modules[i][6] = i % 2 === 0;
    }

    const formatData = (1 << 3) | 0; // EC level L (01), mask 0.
    const formatBits = ((formatData << 10) | bch(formatData, 0x537, 10, 10)) ^ 0x5412;
    for (let i = 0; i < 15; i += 1) {
      const bit = ((formatBits >>> i) & 1) !== 0;
      if (i < 6) modules[i][8] = bit;
      else if (i < 8) modules[i + 1][8] = bit;
      else modules[SIZE - 15 + i][8] = bit;
    }
    for (let i = 0; i < 15; i += 1) {
      const bit = ((formatBits >>> i) & 1) !== 0;
      if (i < 8) modules[8][SIZE - i - 1] = bit;
      else if (i < 9) modules[8][15 - i] = bit;
      else modules[8][15 - i - 1] = bit;
    }
    modules[SIZE - 8][8] = true;

    const versionBits = (VERSION << 12) | bch(VERSION, 0x1f25, 12, 12);
    for (let i = 0; i < 18; i += 1) {
      const bit = ((versionBits >>> i) & 1) !== 0;
      const row = Math.floor(i / 3);
      const col = SIZE - 11 + (i % 3);
      modules[row][col] = bit;
      modules[col][row] = bit;
    }

    const data = finalCodewords(text);
    let byteIndex = 0;
    let bitIndex = 7;
    let direction = -1;
    let row = SIZE - 1;
    for (let col = SIZE - 1; col > 0; col -= 2) {
      if (col === 6) col -= 1;
      while (true) {
        for (let c = 0; c < 2; c += 1) {
          const currentCol = col - c;
          if (modules[row][currentCol] !== null) continue;
          let dark = false;
          if (byteIndex < data.length) dark = ((data[byteIndex] >>> bitIndex) & 1) !== 0;
          if ((row + currentCol) % 2 === 0) dark = !dark; // Mask pattern 0.
          modules[row][currentCol] = dark;
          bitIndex -= 1;
          if (bitIndex < 0) { byteIndex += 1; bitIndex = 7; }
        }
        row += direction;
        if (row < 0 || row >= SIZE) {
          row -= direction;
          direction = -direction;
          break;
        }
      }
    }
    return modules;
  }

  function render(canvas, text) {
    if (!text) throw new Error('二维码内容为空');
    const matrix = createMatrix(text);
    const quiet = 4;
    const scale = 5;
    const dimension = (SIZE + quiet * 2) * scale;
    canvas.width = dimension;
    canvas.height = dimension;
    const context = canvas.getContext('2d', { alpha: false });
    context.fillStyle = '#ffffff';
    context.fillRect(0, 0, dimension, dimension);
    context.fillStyle = '#000000';
    matrix.forEach(function (row, r) {
      row.forEach(function (dark, c) {
        if (dark) context.fillRect((c + quiet) * scale, (r + quiet) * scale, scale, scale);
      });
    });
    return canvas;
  }

  window.BubbleQR = { render: render, createMatrix: createMatrix, maxBytes: MAX_BYTES };
})();
