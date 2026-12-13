(function (root, factory) {
  var api = factory();
  if (typeof module === "object" && module.exports) module.exports = api;
  if (root) root.BendingCalculatorCore = api;
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";

  var DESKTOP_PI = 3.1416;
  var DEFAULT_K_FACTOR = 0.5;

  function CalculationError(message) {
    this.name = "CalculationError";
    this.message = message || "计算失败";
    if (Error.captureStackTrace) Error.captureStackTrace(this, CalculationError);
  }
  CalculationError.prototype = Object.create(Error.prototype);
  CalculationError.prototype.constructor = CalculationError;

  var COPPER_SCHEMES = {
    1: {
      id: 1,
      title: "双折偏移弯",
      description: "两端平行，中间通过两次折弯形成偏移。",
      image: "/bending-calculator/picture/image1.svg",
      resultImage: "/bending-calculator/picture/image7.svg",
      fields: [
        ["L", "水平总长度 L"],
        ["h", "垂直总高度 h"],
        ["L1", "左端直段 L1"],
        ["L2", "右端直段 L2"],
        ["T", "铜排厚度 T"]
      ],
      sample: { L: 240, h: 80, L1: 55, L2: 60, T: 5 }
    },
    2: {
      id: 2,
      title: "单折斜弯",
      description: "一处折弯连接直段与斜段。",
      image: "/bending-calculator/picture/image2.svg",
      resultImage: "/bending-calculator/picture/image7.svg",
      fields: [
        ["L", "水平总长度 L"],
        ["L1", "折弯前直段 L1"],
        ["L2", "折弯后斜段 L2"],
        ["T", "铜排厚度 T"]
      ],
      sample: { L: 140, L1: 60, L2: 100, T: 5 }
    },
    3: {
      id: 3,
      title: "双角斜面弯",
      description: "斜段连接水平段与垂直段，两处角度分别计算。",
      image: "/bending-calculator/picture/image3.svg",
      resultImage: "/bending-calculator/picture/image7.svg",
      fields: [
        ["L", "水平总长度 L"],
        ["h", "垂直总高度 h"],
        ["L1", "水平直段 L1"],
        ["L2", "垂直直段 L2"],
        ["T", "铜排厚度 T"]
      ],
      sample: { L: 190, h: 150, L1: 70, L2: 60, T: 5 }
    },
    4: {
      id: 4,
      title: "偏移弯加直角弯",
      description: "双折偏移后再接一处 90° 直角弯。",
      image: "/bending-calculator/picture/image4.svg",
      resultImage: "/bending-calculator/picture/image8.svg",
      fields: [
        ["L1", "直角弯水平段 L1"],
        ["L2", "偏移水平长度 L2"],
        ["h", "垂直总高度 h"],
        ["h1", "上端直段 h1"],
        ["h2", "中间直段 h2"],
        ["T", "铜排厚度 T"]
      ],
      sample: { L1: 90, L2: 65, h: 190, h1: 55, h2: 60, T: 5 }
    }
  };

  function finiteNumber(value, label) {
    var number = Number(value);
    if (!Number.isFinite(number)) throw new CalculationError("请输入有效数值：" + label + "。");
    return number;
  }

  function positiveNumber(value, label) {
    var number = finiteNumber(value, label);
    if (number <= 0) throw new CalculationError(label + " 必须大于 0。");
    return number;
  }

  function nonNegativeNumber(value, label) {
    var number = finiteNumber(value, label);
    if (number < 0) throw new CalculationError(label + " 不能小于 0。");
    return number;
  }

  function integerAtLeast(value, minimum, label) {
    var number = finiteNumber(value, label);
    if (!Number.isInteger(number) || number < minimum) {
      throw new CalculationError(label + " 必须是大于或等于 " + minimum + " 的整数。");
    }
    return number;
  }

  function factorNumber(value, label) {
    var number = finiteNumber(value, label);
    if (number < 0 || number > 1) throw new CalculationError(label + " 必须在 0 到 1 之间。");
    return number;
  }

  function recommendedInnerRadius(thickness) {
    var t = positiveNumber(thickness, "铜排厚度 T");
    if (t <= 6) return 12;
    if (t >= 8 && t <= 10) return 16;
    if (t >= 12 && t <= 15) return 20;
    throw new CalculationError("该厚度没有参考内 R，请填写实际内 R。");
  }

  function bendDeduction(turnAngleDeg, innerRadius, thickness, kFactor) {
    var angle = positiveNumber(turnAngleDeg, "折弯转角");
    if (angle >= 180) throw new CalculationError("折弯转角必须小于 180°。");
    var radians = angle * Math.PI / 180;
    return 2 * (innerRadius + thickness) * Math.tan(radians / 2) - radians * (innerRadius + kFactor * thickness);
  }

  function generalCalculation(input) {
    input = input || {};
    var segments = (input.segments || []).map(function (value, index) {
      return positiveNumber(value, "第 " + (index + 1) + " 段长度");
    });
    if (!segments.length) throw new CalculationError("至少需要输入一段长度。");

    var thickness = positiveNumber(input.thickness, "板厚 T");
    var bendCount = integerAtLeast(input.bendCount, 1, "下刀次数 N");
    var segmentSum = segments.reduce(function (sum, value) { return sum + value; }, 0);

    if (input.mode === "angle") {
      var kFactor = factorNumber(input.factor, "K 因子");
      var partAngle = positiveNumber(input.partAngle, "零件角度");
      if (partAngle >= 180) throw new CalculationError("零件角度必须小于 180°。");
      var theta = 180 - partAngle;
      var radius = nonNegativeNumber(input.radius, "折弯内半径 R");
      var totalAngle = DESKTOP_PI * (radius + kFactor * thickness) * (theta / 180) * bendCount;
      var total = segmentSum + totalAngle;
      var ossb = Math.tan(theta * Math.PI / 360) * (radius + thickness);
      var ba = (DESKTOP_PI / 180 * theta) * (radius + kFactor * thickness);
      var bd = 2 * ossb - ba;
      return {
        mode: "angle",
        total: total,
        segmentSum: segmentSum,
        formula: "L = ΣL + π×(R+K×T)×(θ/180°)×N",
        substitution: formatNumber(segmentSum) + " + 3.1416×(" + formatNumber(radius) + "+" + formatNumber(kFactor) + "×" + formatNumber(thickness) + ")×(" + formatNumber(theta) + "/180)×" + bendCount,
        details: [
          resultItem("折弯转角 θ", theta, "°"),
          resultItem("外侧退让 OSSB", ossb, "mm"),
          resultItem("折弯余量 BA", ba, "mm"),
          resultItem("折弯扣除 BD", bd, "mm"),
          resultItem("计算 Q 值", bd / thickness, "")
        ]
      };
    }

    var qFactor = positiveNumber(input.factor, "Q 值");
    var deductionSides = integerAtLeast(input.deductionSides, 0, "扣除边数 n");
    var total90 = segmentSum - deductionSides * thickness + bendCount * (2 - qFactor) * thickness;
    if (total90 <= 0) throw new CalculationError("计算结果不大于 0，请检查各段长度和扣除参数。");
    return {
      mode: "90",
      total: total90,
      segmentSum: segmentSum,
      formula: "L = ΣL - n×T + N×(2-Q)×T",
      substitution: formatNumber(segmentSum) + " - " + deductionSides + "×" + formatNumber(thickness) + " + " + bendCount + "×(2-" + formatNumber(qFactor) + ")×" + formatNumber(thickness),
      details: [
        resultItem("各段合计", segmentSum, "mm"),
        resultItem("板厚 T", thickness, "mm"),
        resultItem("Q 值", qFactor, ""),
        resultItem("下刀次数 N", bendCount, "次")
      ]
    };
  }

  function calculateCopper(schemeId, rawValues, options) {
    var scheme = COPPER_SCHEMES[Number(schemeId)];
    if (!scheme) throw new CalculationError("未知的铜排折弯方案。");
    var values = {};
    scheme.fields.forEach(function (field) {
      values[field[0]] = positiveNumber(rawValues && rawValues[field[0]], field[1]);
    });
    var thickness = values.T;
    var k = options && options.kFactor !== undefined ? factorNumber(options.kFactor, "K 因子") : DEFAULT_K_FACTOR;
    var radius = options && options.innerRadius !== undefined && options.innerRadius !== ""
      ? nonNegativeNumber(options.innerRadius, "折弯内 R")
      : recommendedInnerRadius(thickness);
    var result;
    if (scheme.id === 1) result = copperOption1(scheme, values, radius, k);
    else if (scheme.id === 2) result = copperOption2(scheme, values, radius, k);
    else if (scheme.id === 3) result = copperOption3(scheme, values, radius, k);
    else result = copperOption4(scheme, values, radius, k);
    validateCopperResult(result);
    return result;
  }

  function copperOption1(scheme, v, radius, k) {
    var dL = v.L - v.L1 - v.L2;
    var dH = v.h - v.T;
    requireGeometry(dL, "水平总长度 L 必须大于 L1 + L2");
    requireGeometry(dH, "垂直总高度 h 必须大于铜排厚度 T");
    var theta = 2 * Math.atan((-dL + Math.sqrt(dL * dL + dH * dH + 4 * k * v.T * dH)) / (dH + 4 * k * v.T));
    validTurnAngle(theta);
    var bd = bendDeduction(theta * 180 / Math.PI, radius, v.T, k);
    var diagonal = dH / Math.sin(theta) - 2 * Math.tan(theta / 2) * (radius + k * v.T);
    var flat = v.L1 + v.L2 + 2 * Math.tan(theta / 2) * (radius + v.T) + diagonal - 2 * bd;
    return copperResult(scheme, radius, k, flat, [
      resultItem("折弯内角 α", 180 - theta * 180 / Math.PI, "°"),
      resultItem("折弯扣除 BD", bd, "mm")
    ], [v.L1 - bd / 2, flat - (v.L2 - bd / 2)]);
  }

  function copperOption2(scheme, v, radius, k) {
    var projection = v.L - v.L1;
    requireGeometry(projection, "水平总长度 L 必须大于直段 L1");
    var ratio = projection / v.L2;
    if (ratio <= 0 || ratio >= 1) throw new CalculationError("斜段 L2 必须大于水平投影 L - L1。");
    var theta = Math.acos(ratio);
    var bd = bendDeduction(theta * 180 / Math.PI, radius, v.T, k);
    var flat = v.L1 + v.L2 - bd;
    return copperResult(scheme, radius, k, flat, [
      resultItem("折弯内角 α", 180 - theta * 180 / Math.PI, "°"),
      resultItem("折弯扣除 BD", bd, "mm")
    ], [flat / 2], "M1 沿用参考方案定义，位于展开总长中点。");
  }

  function copperOption3(scheme, v, radius, k) {
    var dL = v.L - v.L1;
    var dH = v.h - v.L2;
    requireGeometry(dL, "水平总长度 L 必须大于水平直段 L1");
    requireGeometry(dH, "垂直总高度 h 必须大于垂直直段 L2");
    var diagonal = Math.hypot(dL, dH);
    var theta = Math.atan2(dH, dL);
    validTurnAngle(theta);
    var alpha = 180 - theta * 180 / Math.PI;
    var beta = 90 + theta * 180 / Math.PI;
    var bd1 = bendDeduction(theta * 180 / Math.PI, radius, v.T, k);
    var bd2 = bendDeduction(180 - beta, radius, v.T, k);
    var flat = v.L1 + diagonal + v.L2 - bd1 - bd2;
    var offset1 = (0.5 * (radius + k * v.T) - (radius + v.T)) * Math.tan(theta / 2);
    var offset2 = (0.5 * (radius + k * v.T) - (radius + v.T)) * Math.tan((180 - beta) * Math.PI / 360);
    return copperResult(scheme, radius, k, flat, [
      resultItem("折弯内角 α", alpha, "°"),
      resultItem("折弯内角 β", beta, "°"),
      resultItem("折弯扣除 BD1", bd1, "mm"),
      resultItem("折弯扣除 BD2", bd2, "mm")
    ], [v.L1 + offset1, flat + offset2], "M2 已按从右端向内量取修正，避免折弯线越界。");
  }

  function copperOption4(scheme, v, radius, k) {
    var dH = v.h - v.h1 - v.h2;
    var dL = v.L2 - v.T;
    requireGeometry(dH, "垂直总高度 h 必须大于 h1 + h2");
    requireGeometry(dL, "偏移水平长度 L2 必须大于铜排厚度 T");
    var theta = 2 * Math.atan((-dH + Math.sqrt(dH * dH + dL * dL + 4 * k * v.T * dL)) / (dL + 4 * k * v.T));
    validTurnAngle(theta);
    var bd = bendDeduction(theta * 180 / Math.PI, radius, v.T, k);
    var diagonal = dL / Math.sin(theta) - 2 * Math.tan(theta / 2) * (radius + k * v.T);
    var flat1 = v.h1 + v.h2 / 2 + 2 * Math.tan(theta / 2) * (radius + v.T) + diagonal - 2 * bd;
    var flat2 = v.L1 + v.h2 / 2 - 2 * (radius + v.T) + Math.PI * (radius + k * v.T) / 2;
    var flat = flat1 + flat2;
    var m1 = v.h1 - bd / 2;
    var m2 = flat1 - (v.h2 / 2 - bd / 2);
    var m3 = flat1 + v.h2 / 2 - (radius + v.T) + Math.PI * (radius + k * v.T) / 4;
    return copperResult(scheme, radius, k, flat, [
      resultItem("偏移弯内角 α", 180 - theta * 180 / Math.PI, "°"),
      resultItem("偏移弯扣除 BD", bd, "mm")
    ], [m1, m2, m3], "第三折为 90° 直角弯，中性层弧长按 π(R+K×T)/2 计算。");
  }

  function copperResult(scheme, radius, k, flat, angleItems, foldLines, extraNote) {
    var items = angleItems.concat([
      resultItem("折弯内 R", radius, "mm"),
      resultItem("铜排展开总长", flat, "mm")
    ]);
    foldLines.forEach(function (value, index) { items.push(resultItem("折弯线 M" + (index + 1), value, "mm")); });
    var notes = ["计算采用 K=" + formatNumber(k, 3) + "，尺寸单位为 mm。", "折弯线位置均从展开料起始端量取。"];
    if (extraNote) notes.push(extraNote);
    return { scheme: scheme, total: flat, items: items, foldLines: foldLines, notes: notes, radius: radius, kFactor: k };
  }

  function validateCopperResult(result) {
    result.items.forEach(function (item) {
      if (!Number.isFinite(item.value)) throw new CalculationError("输入组合导致结果无效，请检查尺寸关系。");
    });
    if (result.total <= 0) throw new CalculationError("计算得到的展开总长不大于 0。");
    result.foldLines.forEach(function (line) {
      if (line < -1e-9 || line > result.total + 1e-9) throw new CalculationError("折弯线落在展开料范围之外，请检查直段长度。");
    });
    for (var i = 1; i < result.foldLines.length; i += 1) {
      if (result.foldLines[i - 1] >= result.foldLines[i]) throw new CalculationError("折弯线顺序无效，请调整相邻直段尺寸。");
    }
  }

  function requireGeometry(value, message) {
    if (!Number.isFinite(value) || value <= 0) throw new CalculationError(message + "。");
  }

  function validTurnAngle(radians) {
    if (!Number.isFinite(radians) || radians <= 0 || radians >= Math.PI) throw new CalculationError("输入尺寸无法形成有效折弯角度。");
  }

  function resultItem(label, value, unit) {
    return { label: label, value: value, unit: unit || "" };
  }

  function calculateDifference(customLength, calculatedLength, divisor) {
    var custom = finiteNumber(customLength, "自定义长度");
    var calculated = finiteNumber(calculatedLength, "计算结果总长度");
    var divideBy = positiveNumber(divisor, "除数");
    return (custom - calculated) / divideBy;
  }

  function formatNumber(value, digits) {
    var precision = digits === undefined ? 2 : digits;
    var fixed = Number(value).toFixed(precision);
    return fixed.replace(/\.0+$|(?:(\.\d*?[1-9]))0+$/, "$1");
  }

  return {
    CalculationError: CalculationError,
    COPPER_SCHEMES: COPPER_SCHEMES,
    recommendedInnerRadius: recommendedInnerRadius,
    bendDeduction: bendDeduction,
    generalCalculation: generalCalculation,
    calculateCopper: calculateCopper,
    calculateDifference: calculateDifference,
    formatNumber: formatNumber
  };
});
