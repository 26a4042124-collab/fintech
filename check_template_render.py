"""
Check if template renders correctly
"""
from flask import Flask, render_template_string
import sys

app = Flask(__name__)

try:
    with app.app_context():
        with open('templates/add_transaction.html', 'r', encoding='utf-8') as f:
            template_content = f.read()
        
        # Try to find the OCR_CATEGORIES line
        for i, line in enumerate(template_content.split('\n'), 1):
            if 'OCR_CATEGORIES' in line:
                print(f"Line {i}: {line.strip()}")
                
        # Check for common JavaScript syntax issues
        print("\n=== Checking for potential issues ===")
        
        issues = []
        lines = template_content.split('\n')
        
        for i, line in enumerate(lines, 1):
            # Check for unclosed strings
            if line.count("'") % 2 != 0 and '//' not in line:
                if '{% ' not in line and '{{ ' not in line:
                    issues.append(f"Line {i}: Possible unclosed string: {line.strip()[:80]}")
            
            # Check for function declarations
            if 'function ' in line and line.strip().startswith('function'):
                # Check if previous line is a closing brace
                if i > 1 and lines[i-2].strip() == '}':
                    if lines[i-2].strip() == '}' and not lines[i-1].strip():
                        pass  # OK
                    elif lines[i-1].strip() and lines[i-1].strip() not in ['', '// ===', '// ---']:
                        issues.append(f"Line {i}: Possible missing separator before function: {line.strip()[:60]}")
        
        if issues:
            print("\n⚠️  Potential issues found:")
            for issue in issues[:10]:  # Show first 10
                print(f"  {issue}")
        else:
            print("✓ No obvious syntax issues found")
            
        # Check if ocr_categories is passed to template
        print("\n=== Checking template context ===")
        print("Note: 'ocr_categories' variable must be passed from app.py route")
        print("Check if '/add-transaction' route includes: ocr_categories=[...] in render_template()")
        
except Exception as e:
    print(f"❌ Error: {e}")
    import traceback
    traceback.print_exc()
    sys.exit(1)
