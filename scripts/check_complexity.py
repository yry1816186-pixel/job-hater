"""job-hater 圈复杂度门禁（radon 引擎，独立可运行）。

用法（仓库根目录）::

    python scripts/check_complexity.py                 # 检查 jobhater/ 全包
    python scripts/check_complexity.py jobhater/services/matching.py

规则（规格 Phase C quality_contract: cyclomatic_complexity_max）::

    1. 单函数/方法最大圈复杂度 <= 12（McCabe，radon 计数口径）
    2. 模块平均圈复杂度 <= 10（等价 xenon --max-modules B，rank B = 6..10）
    3. 全包平均圈复杂度 <= 5（等价 xenon --max-average A，rank A = 1..5）

为何不直接用 xenon -b 12：xenon 0.9.x 的 -b/--max-absolute 只接受 rank 字母
（A..F），传入 "12" 时按字符串比较任何 rank 都大于 "12"，全部块被误判超限；
且 rank 粒度（B=≤10、C=≤20）无法表达 12。本脚本用 radon API 精确执行数值
阈值；模块均值/总体均值两道与 xenon 字母阈值语义一致，双工具交叉验证。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from radon.complexity import cc_visit
from radon.visitors import Function

MAX_BLOCK_CC = 12
MAX_MODULE_AVG = 10.0
MAX_TOTAL_AVG = 5.0


def check(path: Path) -> tuple[list[str], float, float, int]:
    """返回（超限明细，模块均值最大值，全包平均复杂度，扫描文件数）。"""
    offenders: list[str] = []
    module_avgs: list[float] = []
    total_cc = 0
    total_blocks = 0
    files = [path] if path.is_file() else sorted(path.rglob("*.py"))
    for py in files:
        # cc_visit 平铺结果已含类方法（Function 且 classname 非空），
        # 无需再下钻 Class.methods（否则方法被双计）。
        blocks = list(cc_visit(py.read_text(encoding="utf-8")))
        module_cc = sum(b.complexity for b in blocks)
        if blocks:
            module_avgs.append(module_cc / len(blocks))
        total_cc += module_cc
        total_blocks += len(blocks)
        for b in blocks:
            if isinstance(b, Function) and b.complexity > MAX_BLOCK_CC:
                kind = "method" if getattr(b, "classname", None) else "function"
                offenders.append(f"{py.as_posix()}:{b.lineno} {kind} {b.name} cc={b.complexity}")
    worst_module_avg = max(module_avgs, default=0.0)
    total_avg = total_cc / total_blocks if total_blocks else 0.0
    return offenders, worst_module_avg, total_avg, len(files)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("path", nargs="?", default="jobhater", help="待检查目录（默认 jobhater/）")
    args = parser.parse_args()

    offenders, worst_module_avg, total_avg, n_files = check(Path(args.path))
    failed = False
    if offenders:
        failed = True
        print(f"[complexity] 单函数圈复杂度 > {MAX_BLOCK_CC}（McCabe/radon 口径）:")
        for line in offenders:
            print(f"  {line}")
    if worst_module_avg > MAX_MODULE_AVG:
        failed = True
        print(f"[complexity] 最差模块平均圈复杂度 {worst_module_avg:.2f} > {MAX_MODULE_AVG:.0f}"
              "（等价 xenon --max-modules B）")
    if n_files > 1 and total_avg > MAX_TOTAL_AVG:
        # 全包均值是包级门禁，单文件抽查时不适用（单文件均值天然偏差大）
        failed = True
        print(f"[complexity] 全包平均圈复杂度 {total_avg:.2f} > {MAX_TOTAL_AVG:.0f}"
              "（等价 xenon --max-average A）")
    if failed:
        print(f"[complexity] FAIL（超限块 {len(offenders)} 个）")
        return 1
    print(f"[complexity] PASS（最大单块 <= {MAX_BLOCK_CC}，最差模块均值 "
          f"{worst_module_avg:.2f}，全包均值 {total_avg:.2f}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
