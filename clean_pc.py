import shutil
import tempfile
from pathlib import Path


def clean_temp_and_pycache() -> None:
    print("==================================================")
    print("🧹 กำลังเริ่มกวาดไฟล์ขยะและแคชในเครื่องของคุณครู...")
    print("==================================================")

    # 1. ล้างไฟล์ขยะชั่วคราวในโฟลเดอร์ Temp ของ Windows
    temp_dir = Path(tempfile.gettempdir())
    removed_temp = 0
    for item in temp_dir.iterdir():
        try:
            if item.is_file() or item.is_symlink():
                item.unlink()
            elif item.is_dir():
                shutil.rmtree(item)
            removed_temp += 1
        except Exception:
            pass

    # 2. ล้างโฟลเดอร์แคช __pycache__ ในโฟลเดอร์โปรเจกต์
    project_paths = [Path("C:/pro_lawyer_clerk"), Path.cwd()]
    removed_cache = 0
    visited = set()

    for base_path in project_paths:
        if base_path.exists():
            for cache_dir in base_path.rglob("__pycache__"):
                resolved = str(cache_dir.resolve())
                if resolved not in visited:
                    visited.add(resolved)
                    try:
                        shutil.rmtree(cache_dir)
                        removed_cache += 1
                    except Exception:
                        pass

    print(f"✅ ล้างไฟล์ขยะชั่วคราว (Temp) สำเร็จ: {removed_temp} รายการ")
    print(f"✨ ล้างแคชโปรเจกต์ (__pycache__) สำเร็จ: {removed_cache} โฟลเดอร์")
    print("==================================================")
    input("\n🎉 เครื่องสะอาดเรียบร้อย! กดปุ่ม Enter เพื่อปิดหน้าต่างนี้...")


if __name__ == "__main__":
    clean_temp_and_pycache()
