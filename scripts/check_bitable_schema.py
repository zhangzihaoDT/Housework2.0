"""检查多维表格字段完整性"""

import asyncio
import logging
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


async def main():
    from app.bitable_client import bitable_client

    if not bitable_client.is_configured:
        print("FEISHU_BITABLE_APP_TOKEN 未配置，跳过检查")
        return

    print("=" * 60)
    print("多维表格字段完整性检查")
    print("=" * 60)

    result = await bitable_client.validate_required_fields()

    print("\n--- raw_inputs ---")
    ri = result["raw_inputs"]
    print(f"当前字段 ({len(ri['fields'])}): {ri['fields']}")
    if ri["ok"]:
        print("缺失字段: 无")
        print("✅ raw_inputs 字段完整")
    else:
        print(f"❌ 缺失字段: {ri['missing']}")
        print("请手动在飞书多维表格中添加以上缺失字段")

    print("\n--- chore_records ---")
    cr = result["chore_records"]
    print(f"当前字段 ({len(cr['fields'])}): {cr['fields']}")
    if cr["ok"]:
        print("缺失字段: 无")
        print("✅ chore_records 字段完整")
    else:
        print(f"❌ 缺失字段: {cr['missing']}")
        print("请手动在飞书多维表格中添加以上缺失字段")
    if cr.get("optional_missing"):
        print(f"建议补充字段: {cr['optional_missing']}（用于保存更细的叶子动作）")

    fb = result["family_bills"]
    print("\n--- 家庭账单 ---")
    if not fb["configured"]:
        print("FEISHU_TABLE_FAMILY_BILLS 未配置，跳过检查")
    else:
        print(f"当前字段 ({len(fb['fields'])}): {fb['fields']}")
        if fb["ok"]:
            print("缺失字段: 无")
            print("✅ 家庭账单字段完整")
        else:
            print(f"❌ 缺失字段: {fb['missing']}")
            print("请手动在飞书「家庭账单」表中添加以上缺失字段")
        if fb.get("optional_missing"):
            print(f"建议补充字段: {fb['optional_missing']}")

    all_ok = ri["ok"] and cr["ok"] and fb["ok"]
    print("\n" + "=" * 60)
    if all_ok:
        print("所有字段完整 ✅")
    else:
        print("存在缺失字段，请修复后重试 ❌")
    print("=" * 60)


if __name__ == "__main__":
    asyncio.run(main())
