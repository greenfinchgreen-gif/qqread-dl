"""离线转换单行键值文本，只写入显式指定的 JSON 文件。"""
from __future__ import annotations

import argparse
import getpass
import re
import sys
from pathlib import Path

from qqread_output import save_json


def parse_fields(text: str) -> dict[str, str]:
    """按分号分隔字段，保留首个等号之后的原文，任一字段无效则整行拒绝。"""
    if not isinstance(text, str):
        raise TypeError("输入必须是文本")
    # 粘贴和管道输入都允许一个 UTF-8 BOM 及一个行尾。
    if text.startswith("\ufeff"):
        text = text[1:]
    text = re.sub(r"\r?\n\Z", "", text)
    if re.search(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff]", text):
        raise ValueError("只接受单行文本，不能含控制字符")
    text = re.sub(r"^ *Cookie: *", "", text, flags=re.ASCII | re.IGNORECASE)
    text = re.sub(r"; *\Z", "", text)
    if not text.strip(" "):
        raise ValueError("请输入至少一个键值对")

    fields = {}
    for index, part in enumerate(text.split(";"), 1):
        name, sep, value = part.partition("=")
        name = name.strip(" ")
        if not sep or not re.fullmatch(r"[a-zA-Z0-9!#$%&'*+.^_`|~-]+", name):
            raise ValueError(f"第 {index} 项格式错误，请使用 名称=值")
        if name in fields:
            raise ValueError(f"第 {index} 项字段名重复")
        fields[name] = value
    return fields


def convert_text_to_json(text: str, output: str | Path) -> int:
    """完整校验后原子替换目标，成功时返回字段数。"""
    target = Path(output)
    if target.suffix.lower() != ".json":
        raise ValueError("输出文件名应以 .json 结尾")
    fields = parse_fields(text)
    save_json(target, fields, replace=True)
    return len(fields)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="从标准输入读取一行分号分隔的键值对，离线转换为 JSON")
    parser.add_argument("output", type=Path, help="目标 .json 文件，转换成功后替换同名文件")
    args = parser.parse_args(argv)
    try:
        if sys.stdin.isatty():
            text = getpass.getpass("粘贴一行键值对后回车（输入不显示）：")
        else:
            text = sys.stdin.buffer.read().decode("utf-8")
        count = convert_text_to_json(text, args.output)
    except (EOFError, KeyboardInterrupt):
        print("已取消转换。", file=sys.stderr)
        return 1
    except UnicodeError:
        print("转换失败，请检查输入是否为 UTF-8 文本。", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(f"转换失败，{exc}。", file=sys.stderr)
        return 1
    except OSError:
        print("转换失败，请检查输入、目标路径和读写权限。", file=sys.stderr)
        return 1
    print(f"已写入 JSON，共 {count} 个字段。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
