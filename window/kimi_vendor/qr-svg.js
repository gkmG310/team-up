/* Team Up offline QR Code encoder (ISO/IEC 18004 Byte Mode, Versions 1-6, EC level M).
 * Zero dependencies, strict-CSP safe (DOM nodes built via createElementNS only, no network requests).
 * Exposes window.TeamUpQrSvg = { encode, renderSvg, renderSvgString } and CommonJS module.exports.
 */
(function () {
  "use strict";

  const EC_LEVEL_M = "M";
  const FORMAT_BITS_M = 0;
  const ECC_CODEWORDS_PER_BLOCK = [0, 10, 16, 26, 18, 24, 16];
  const NUM_EC_BLOCKS = [0, 1, 1, 1, 2, 2, 4];
  const MIN_VERSION = 1;
  const MAX_VERSION = 6;
  const QUIET_ZONE = 4;
  const MASK_COUNT = 8;

  function utf8Bytes(text) {
    const input = text === undefined || text === null ? "" : String(text);
    const bytes = [];
    for (let i = 0; i < input.length; i++) {
      let code = input.charCodeAt(i);
      if (code >= 0xd800 && code <= 0xdbff && i + 1 < input.length) {
        const next = input.charCodeAt(i + 1);
        if (next >= 0xdc00 && next <= 0xdfff) {
          code = 0x10000 + ((code - 0xd800) << 10) + (next - 0xdc00);
          i++;
        }
      }
      if (code < 0x80) {
        bytes.push(code);
      } else if (code < 0x800) {
        bytes.push(0xc0 | (code >> 6), 0x80 | (code & 0x3f));
      } else if (code < 0x10000) {
        bytes.push(0xe0 | (code >> 12), 0x80 | ((code >> 6) & 0x3f), 0x80 | (code & 0x3f));
      } else {
        bytes.push(
          0xf0 | (code >> 18),
          0x80 | ((code >> 12) & 0x3f),
          0x80 | ((code >> 6) & 0x3f),
          0x80 | (code & 0x3f)
        );
      }
    }
    return bytes;
  }

  function rawDataModules(version) {
    let result = (16 * version + 128) * version + 64;
    if (version >= 2) {
      const numAlign = Math.floor(version / 7) + 2;
      result -= (25 * numAlign - 10) * numAlign - 55;
      if (version >= 7) result -= 36;
    }
    return result;
  }

  function totalCodewords(version) {
    return Math.floor(rawDataModules(version) / 8);
  }

  function eccCodewordsPerBlock(version) {
    return ECC_CODEWORDS_PER_BLOCK[version];
  }

  function numEcBlocks(version) {
    return NUM_EC_BLOCKS[version];
  }

  function dataCodewordsFor(version) {
    return totalCodewords(version) - eccCodewordsPerBlock(version) * numEcBlocks(version);
  }

  function byteCapacity(version) {
    // 4-bit Byte Mode indicator + 8-bit character count (versions 1-9) = 12 bits overhead.
    return Math.floor((dataCodewordsFor(version) * 8 - 12) / 8);
  }

  function pickVersion(byteLen) {
    for (let version = MIN_VERSION; version <= MAX_VERSION; version++) {
      if (byteLen <= byteCapacity(version)) return version;
    }
    throw new RangeError(
      "TeamUpQrSvg: input exceeds QR Version 6-M capacity (" + byteCapacity(MAX_VERSION) + " bytes)"
    );
  }

  function buildDataCodewords(bytes, version) {
    const capacityBits = dataCodewordsFor(version) * 8;
    const bits = [];
    const pushBits = (value, count) => {
      for (let i = count - 1; i >= 0; i--) bits.push((value >>> i) & 1);
    };
    pushBits(0x4, 4);
    pushBits(bytes.length, 8);
    for (let i = 0; i < bytes.length; i++) pushBits(bytes[i], 8);

    const remaining = capacityBits - bits.length;
    const terminatorBits = Math.min(4, Math.max(0, remaining));
    for (let i = 0; i < terminatorBits; i++) bits.push(0);
    while (bits.length % 8 !== 0) bits.push(0);

    const codewords = [];
    for (let i = 0; i < bits.length; i += 8) {
      let value = 0;
      for (let j = 0; j < 8; j++) value = (value << 1) | bits[i + j];
      codewords.push(value);
    }
    let padToggle = 0;
    while (codewords.length < dataCodewordsFor(version)) {
      codewords.push(padToggle === 0 ? 0xec : 0x11);
      padToggle ^= 1;
    }
    return codewords;
  }

  function gfMultiply(x, y) {
    let z = 0;
    for (let i = 7; i >= 0; i--) {
      z = (z << 1) ^ ((z >>> 7) * 0x11d);
      z ^= ((y >>> i) & 1) * x;
    }
    return z & 0xff;
  }

  function rsComputeDivisor(degree) {
    const result = new Array(degree).fill(0);
    result[degree - 1] = 1;
    let root = 1;
    for (let i = 0; i < degree; i++) {
      for (let j = 0; j < degree; j++) {
        result[j] = gfMultiply(result[j], root);
        if (j + 1 < degree) result[j] ^= result[j + 1];
      }
      root = gfMultiply(root, 0x02);
    }
    return result;
  }

  function rsComputeRemainder(data, divisor) {
    const result = new Array(divisor.length).fill(0);
    for (let i = 0; i < data.length; i++) {
      const factor = data[i] ^ result[0];
      for (let j = 0; j < result.length - 1; j++) result[j] = result[j + 1];
      result[result.length - 1] = 0;
      for (let j = 0; j < result.length; j++) {
        result[j] ^= gfMultiply(divisor[j], factor);
      }
    }
    return result;
  }

  function addEccAndInterleave(data, version) {
    const blocksCount = numEcBlocks(version);
    const blockEccLen = eccCodewordsPerBlock(version);
    const rawCodewords = totalCodewords(version);
    const numShortBlocks = blocksCount - (rawCodewords % blocksCount);
    const shortBlockLen = Math.floor(rawCodewords / blocksCount);
    const divisor = rsComputeDivisor(blockEccLen);
    const blocks = [];
    let offset = 0;
    for (let i = 0; i < blocksCount; i++) {
      const dataLen = shortBlockLen - blockEccLen + (i < numShortBlocks ? 0 : 1);
      const dat = data.slice(offset, offset + dataLen);
      offset += dat.length;
      const ecc = rsComputeRemainder(dat, divisor);
      if (i < numShortBlocks) dat.push(0);
      blocks.push(dat.concat(ecc));
    }
    const result = [];
    for (let i = 0; i < blocks[0].length; i++) {
      for (let j = 0; j < blocks.length; j++) {
        if (i !== shortBlockLen - blockEccLen || j >= numShortBlocks) {
          result.push(blocks[j][i]);
        }
      }
    }
    return result;
  }

  function getBit(value, index) {
    return ((value >>> index) & 1) !== 0;
  }

  function drawFinderPattern(setFunction, cx, cy) {
    for (let dy = -4; dy <= 4; dy++) {
      for (let dx = -4; dx <= 4; dx++) {
        const dist = Math.max(Math.abs(dx), Math.abs(dy));
        setFunction(cx + dx, cy + dy, dist !== 2 && dist !== 4);
      }
    }
  }

  function drawAlignmentPattern(setFunction, cx, cy) {
    for (let dy = -2; dy <= 2; dy++) {
      for (let dx = -2; dx <= 2; dx++) {
        const dist = Math.max(Math.abs(dx), Math.abs(dy));
        setFunction(cx + dx, cy + dy, dist !== 1);
      }
    }
  }

  function alignmentPatternPositions(version) {
    if (version === 1) return [];
    const size = version * 4 + 17;
    return [6, size - 7];
  }

  function drawFormatBits(setFunction, size, mask) {
    const data = (FORMAT_BITS_M << 3) | (mask & 7);
    let rem = data;
    for (let i = 0; i < 10; i++) {
      rem = (rem << 1) ^ ((rem >>> 9) * 0x537);
    }
    const bits = ((data << 10) | (rem & 0x3ff)) ^ 0x5412;

    for (let i = 0; i <= 5; i++) setFunction(8, i, getBit(bits, i));
    setFunction(8, 7, getBit(bits, 6));
    setFunction(8, 8, getBit(bits, 7));
    setFunction(7, 8, getBit(bits, 8));
    for (let i = 9; i < 15; i++) setFunction(14 - i, 8, getBit(bits, i));

    for (let i = 0; i < 8; i++) setFunction(size - 1 - i, 8, getBit(bits, i));
    for (let i = 8; i < 15; i++) setFunction(8, size - 15 + i, getBit(bits, i));
    setFunction(8, size - 8, true);
  }

  function drawFunctionPatterns(modules, isFunction, version, mask) {
    const size = version * 4 + 17;
    const setFunction = (x, y, dark) => {
      if (x < 0 || y < 0 || x >= size || y >= size) return;
      modules[y][x] = Boolean(dark);
      isFunction[y][x] = true;
    };

    // Timing patterns first; finder patterns overwrite the corner sections.
    for (let i = 0; i < size; i++) {
      setFunction(6, i, i % 2 === 0);
      setFunction(i, 6, i % 2 === 0);
    }

    drawFinderPattern(setFunction, 3, 3);
    drawFinderPattern(setFunction, size - 4, 3);
    drawFinderPattern(setFunction, 3, size - 4);

    const alignPositions = alignmentPatternPositions(version);
    const numAlign = alignPositions.length;
    for (let i = 0; i < numAlign; i++) {
      for (let j = 0; j < numAlign; j++) {
        const skip = (i === 0 && j === 0)
          || (i === 0 && j === numAlign - 1)
          || (i === numAlign - 1 && j === 0);
        if (!skip) drawAlignmentPattern(setFunction, alignPositions[i], alignPositions[j]);
      }
    }

    drawFormatBits(setFunction, size, mask);
  }

  function placeData(modules, isFunction, size, codewords) {
    const totalBits = codewords.length * 8;
    let bitIndex = 0;
    for (let right = size - 1; right >= 1; right -= 2) {
      if (right === 6) right = 5;
      for (let vert = 0; vert < size; vert++) {
        for (let j = 0; j < 2; j++) {
          const x = right - j;
          const upward = ((right + 1) & 2) === 0;
          const y = upward ? size - 1 - vert : vert;
          if (!isFunction[y][x]) {
            if (bitIndex < totalBits) {
              const byte = codewords[bitIndex >>> 3];
              modules[y][x] = getBit(byte, 7 - (bitIndex & 7));
              bitIndex++;
            } else {
              modules[y][x] = false;
            }
          }
        }
      }
    }
  }

  function maskCondition(mask, x, y) {
    switch (mask) {
      case 0: return (x + y) % 2 === 0;
      case 1: return y % 2 === 0;
      case 2: return x % 3 === 0;
      case 3: return (x + y) % 3 === 0;
      case 4: return (Math.floor(x / 3) + Math.floor(y / 2)) % 2 === 0;
      case 5: return (x * y) % 2 + (x * y) % 3 === 0;
      case 6: return ((x * y) % 2 + (x * y) % 3) % 2 === 0;
      case 7: return ((x + y) % 2 + (x * y) % 3) % 2 === 0;
      default: return false;
    }
  }

  function applyMask(modules, isFunction, size, mask) {
    for (let y = 0; y < size; y++) {
      for (let x = 0; x < size; x++) {
        if (!isFunction[y][x] && maskCondition(mask, x, y)) {
          modules[y][x] = !modules[y][x];
        }
      }
    }
  }

  function penaltyScore(modules, size) {
    let score = 0;

    // Rule 1: runs of five or more same-colored modules in row/column.
    for (let y = 0; y < size; y++) {
      let runColor = modules[y][0];
      let runLen = 1;
      for (let x = 1; x <= size; x++) {
        if (x < size && modules[y][x] === runColor) {
          runLen++;
        } else {
          if (runLen >= 5) score += 3 + (runLen - 5);
          if (x < size) {
            runColor = modules[y][x];
            runLen = 1;
          }
        }
      }
    }
    for (let x = 0; x < size; x++) {
      let runColor = modules[0][x];
      let runLen = 1;
      for (let y = 1; y <= size; y++) {
        if (y < size && modules[y][x] === runColor) {
          runLen++;
        } else {
          if (runLen >= 5) score += 3 + (runLen - 5);
          if (y < size) {
            runColor = modules[y][x];
            runLen = 1;
          }
        }
      }
    }

    // Rule 2: 2x2 blocks of the same color.
    for (let y = 0; y < size - 1; y++) {
      for (let x = 0; x < size - 1; x++) {
        const color = modules[y][x];
        if (modules[y][x + 1] === color && modules[y + 1][x] === color && modules[y + 1][x + 1] === color) {
          score += 3;
        }
      }
    }

    // Rule 3: finder-like 1:1:3:1:1 pattern with four light modules on either side.
    const pattern = [true, false, true, true, true, false, true];
    const scanLine = (getCell) => {
      for (let i = 0; i <= size - 7; i++) {
        let matched = true;
        for (let k = 0; k < 7; k++) {
          if (getCell(i + k) !== pattern[k]) {
            matched = false;
            break;
          }
        }
        if (!matched) continue;
        let lightBefore = true;
        for (let k = 1; k <= 4; k++) {
          if (i - k >= 0 && getCell(i - k)) {
            lightBefore = false;
            break;
          }
        }
        let lightAfter = true;
        for (let k = 1; k <= 4; k++) {
          if (i + 6 + k < size && getCell(i + 6 + k)) {
            lightAfter = false;
            break;
          }
        }
        if (lightBefore) score += 40;
        if (lightAfter) score += 40;
      }
    };
    for (let y = 0; y < size; y++) scanLine((x) => modules[y][x]);
    for (let x = 0; x < size; x++) scanLine((y) => modules[y][x]);

    // Rule 4: dark/light balance.
    let darkCount = 0;
    for (let y = 0; y < size; y++) {
      for (let x = 0; x < size; x++) {
        if (modules[y][x]) darkCount++;
      }
    }
    const total = size * size;
    const darkPercent = (darkCount * 100) / total;
    score += Math.floor(Math.abs(darkPercent - 50) / 5) * 10;
    return score;
  }

  function buildMatrix(version, codewords) {
    const size = version * 4 + 17;
    const modules = [];
    const isFunction = [];
    for (let y = 0; y < size; y++) {
      modules.push(new Array(size).fill(false));
      isFunction.push(new Array(size).fill(false));
    }
    drawFunctionPatterns(modules, isFunction, version, 0);
    placeData(modules, isFunction, size, codewords);

    let chosenMask = 0;
    let minPenalty = Infinity;
    for (let mask = 0; mask < MASK_COUNT; mask++) {
      applyMask(modules, isFunction, size, mask);
      drawFormatBits((x, y, dark) => {
        modules[y][x] = Boolean(dark);
        isFunction[y][x] = true;
      }, size, mask);
      const penalty = penaltyScore(modules, size);
      if (penalty < minPenalty) {
        minPenalty = penalty;
        chosenMask = mask;
      }
      applyMask(modules, isFunction, size, mask);
    }
    applyMask(modules, isFunction, size, chosenMask);
    drawFormatBits((x, y, dark) => {
      modules[y][x] = Boolean(dark);
      isFunction[y][x] = true;
    }, size, chosenMask);
    return { size, modules, mask: chosenMask, penalty: minPenalty };
  }

  function encode(text) {
    const input = text === undefined || text === null ? "" : String(text);
    const bytes = utf8Bytes(input);
    const version = pickVersion(bytes.length);
    const size = version * 4 + 17;
    const dataCodewords = buildDataCodewords(bytes, version);
    const codewords = addEccAndInterleave(dataCodewords, version);
    const built = buildMatrix(version, codewords);
    const matrix = built.modules.map((row) => row.map((cell) => (cell ? 1 : 0)));
    const modules = built.modules.map((row) => row.slice());
    return {
      version,
      size,
      mask: built.mask,
      penalty: built.penalty,
      errorCorrectionLevel: EC_LEVEL_M,
      quietZone: QUIET_ZONE,
      byteLength: bytes.length,
      dataCodewords: dataCodewords.length,
      totalCodewords: codewords.length,
      matrix,
      modules,
    };
  }

  function sanitizeBorder(value) {
    if (value === undefined || value === null) return QUIET_ZONE;
    const numeric = Number(value);
    if (!Number.isFinite(numeric)) return QUIET_ZONE;
    return Math.max(0, Math.min(16, Math.floor(numeric)));
  }

  function sanitizeSize(value) {
    const numeric = Number(value);
    if (!Number.isFinite(numeric) || numeric <= 0) return 240;
    return Math.max(64, Math.min(2048, Math.floor(numeric)));
  }

  function escapeXml(value) {
    return String(value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&apos;");
  }

  function resolveOptions(opts) {
    const options = opts && typeof opts === "object" ? opts : {};
    const border = sanitizeBorder(options.border);
    const pixelSize = sanitizeSize(options.size);
    const dark = typeof options.dark === "string" && options.dark.trim() ? options.dark.trim() : "#000000";
    const light = typeof options.light === "string" && options.light.trim() ? options.light.trim() : "#ffffff";
    const label = typeof options.label === "string" && options.label.trim() ? options.label.trim() : "QR code";
    return { border, pixelSize, dark, light, label };
  }

  function renderSvgString(text, opts) {
    const qr = encode(text);
    const options = resolveOptions(opts);
    const border = options.border;
    const total = qr.size + border * 2;
    const parts = [
      '<svg xmlns="http://www.w3.org/2000/svg"',
      ' viewBox="0 0 ' + total + " " + total + '"',
      ' width="' + options.pixelSize + '"',
      ' height="' + options.pixelSize + '"',
      ' role="img"',
      ' aria-label="' + escapeXml(options.label) + '"',
      ' shape-rendering="crispEdges">',
      '<rect width="' + total + '" height="' + total + '" fill="' + escapeXml(options.light) + '"/>',
      '<g fill="' + escapeXml(options.dark) + '">',
    ];
    for (let y = 0; y < qr.size; y++) {
      for (let x = 0; x < qr.size; x++) {
        if (!qr.modules[y][x]) continue;
        parts.push(
          '<rect x="' + (x + border) + '" y="' + (y + border) + '" width="1" height="1"/>'
        );
      }
    }
    parts.push("</g></svg>");
    return parts.join("");
  }

  function renderSvg(text, opts) {
    const qr = encode(text);
    const options = resolveOptions(opts);
    const doc = opts && opts.document
      ? opts.document
      : (typeof document !== "undefined" ? document : null);
    if (!doc || typeof doc.createElementNS !== "function") {
      throw new Error("TeamUpQrSvg.renderSvg requires a DOM document");
    }
    const namespace = "http://www.w3.org/2000/svg";
    const border = options.border;
    const total = qr.size + border * 2;
    const svg = doc.createElementNS(namespace, "svg");
    svg.setAttribute("xmlns", namespace);
    svg.setAttribute("viewBox", "0 0 " + total + " " + total);
    svg.setAttribute("width", String(options.pixelSize));
    svg.setAttribute("height", String(options.pixelSize));
    svg.setAttribute("role", "img");
    svg.setAttribute("aria-label", options.label);
    svg.setAttribute("shape-rendering", "crispEdges");
    svg.setAttribute("focusable", "false");

    const background = doc.createElementNS(namespace, "rect");
    background.setAttribute("width", String(total));
    background.setAttribute("height", String(total));
    background.setAttribute("fill", options.light);
    svg.appendChild(background);

    const group = doc.createElementNS(namespace, "g");
    group.setAttribute("fill", options.dark);
    for (let y = 0; y < qr.size; y++) {
      for (let x = 0; x < qr.size; x++) {
        if (!qr.modules[y][x]) continue;
        const cell = doc.createElementNS(namespace, "rect");
        cell.setAttribute("x", String(x + border));
        cell.setAttribute("y", String(y + border));
        cell.setAttribute("width", "1");
        cell.setAttribute("height", "1");
        group.appendChild(cell);
      }
    }
    svg.appendChild(group);
    return svg;
  }

  const api = {
    encode,
    renderSvg,
    renderSvgString,
  };

  const root = typeof window !== "undefined"
    ? window
    : (typeof globalThis !== "undefined" ? globalThis : null);
  if (root) root.TeamUpQrSvg = api;
  if (typeof module !== "undefined" && module && module.exports) {
    module.exports = api;
  }
})();
