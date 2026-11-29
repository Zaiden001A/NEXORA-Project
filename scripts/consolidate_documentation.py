import os
from pathlib import Path

ROOT = Path(".")

files_order = [
    ("SECTION 1: FINAL PROJECT COMPLETION & ACCEPTANCE REPORT", "FINAL_PROJECT_REPORT.md"),
    ("SECTION 2: SYSTEM ARCHITECTURE SPECIFICATION", "PROJECT_ARCHITECTURE.md"),
    ("SECTION 3: FEATURE VERIFICATION MATRIX (15 CORE CAPABILITIES)", "FINAL_FEATURE_VERIFICATION_MATRIX.md"),
    ("SECTION 4: TEST RESULTS & LIVE INTEGRATION VERIFICATION", "FINAL_TEST_RESULTS.md"),
    ("SECTION 5: REMAINING ISSUES & DEFECT REMEDIATION REGISTER", "REMAINING_ISSUES.md"),
    ("SECTION 6: LOCAL RUN & OPERATOR MANUAL", "LOCAL_RUN_GUIDE.md"),
    ("SECTION 7: PRODUCTION DEPLOYMENT GUIDE", "DEPLOYMENT_GUIDE.md")
]

toc_lines = []
content_blocks = []

header = """# ENTERPRISE INTELLIGENCE AND DECISION SUPPORT PLATFORM
## Complete Consolidated Project Documentation & Acceptance Dossier
*Generated on: November 27, 2026 | Platform Version: 1.0.0 | Environment: Production-Ready Local Workspace*

---

## Master Table of Contents

"""

for i, (title, filename) in enumerate(files_order, 1):
    slug = f"section-{i}"
    toc_lines.append(f"{i}. [{title}](#section-{i})")
    
    filepath = ROOT / filename
    if filepath.exists():
        raw_text = filepath.read_text(encoding="utf-8")
        block = f"""
<a id="section-{i}"></a>

---
---

# {title}
*Source Document: `{filename}`*

---

{raw_text}
"""
        content_blocks.append(block)
    else:
        print(f"Warning: {filename} does not exist!")

master_content = header + "\n".join(toc_lines) + "\n\n" + "".join(content_blocks)

output_file = ROOT / "COMPLETE_PROJECT_DOCUMENTATION.md"
output_file.write_text(master_content, encoding="utf-8")
print(f"Successfully generated {output_file} ({len(master_content)} bytes).")
