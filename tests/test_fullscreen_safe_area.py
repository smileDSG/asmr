"""Regression tests for Edge-to-Edge fullscreen & safe-area handling (Web + Android shell)."""

import json
import os
import re
import subprocess
import tempfile
import xml.etree.ElementTree as ET

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SITE = os.path.join(BASE, "product_site")
APP = os.path.join(BASE, "app")

THEME_COLOR_PAGES = [
    "m.html",
    "home.html",
    "agent.html",
    "auth.html",
    "community.html",
    "diy.html",
    "ear_test.html",
    "gate.html",
    "index.html",
    "install.html",
    "me.html",
    "player.html",
    "pricing.html",
    "stitch.html",
]


def _read(path):
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def test_html_viewport_and_theme_color():
    for name in THEME_COLOR_PAGES:
        txt = _read(os.path.join(SITE, name))
        assert "viewport-fit=cover" in txt, f"{name} missing viewport-fit=cover"
        assert re.search(
            r'<meta\s+name=["\']theme-color["\']\s+content=["\']#[0-9a-fA-F]{6}["\']', txt
        ), f"{name} missing <meta name='theme-color'>"
    print(f"  -> PASS: {len(THEME_COLOR_PAGES)} HTML pages have viewport-fit=cover and theme-color")


def test_safe_area_css_and_bridge():
    m_html = _read(os.path.join(SITE, "m.html"))
    assert 'id="safeProbe"' in m_html, "m.html missing #safeProbe"
    assert "window.__yexiApplySafeInsets" in m_html, "m.html missing __yexiApplySafeInsets"
    assert "syncSafeArea" in m_html, "m.html missing syncSafeArea"
    assert "iframe.diy-pane" in m_html, "m.html missing nested diy-pane forwarding"

    shell_js = _read(os.path.join(SITE, "yexi_shell.js"))
    assert "syncParentSafeInsets" in shell_js, "yexi_shell.js missing syncParentSafeInsets"
    assert "embed=1" in shell_js, "yexi_shell.js missing embed=1 top-inset guard"

    theme_css = _read(os.path.join(SITE, "theme.css"))
    assert "--y-sat:" in theme_css and "--y-sab:" in theme_css, "theme.css missing --y-sat/--y-sab"
    assert "calc(20px + var(--y-sat))" in theme_css, "theme.css .top missing --y-sat"
    assert "calc(14px + var(--y-sat))" in theme_css, "theme.css mobile .top missing --y-sat"
    assert "calc(8px + var(--y-sab))" in theme_css, "theme.css .tabbar missing --y-sab"

    page_checks = {
        "home.html": ["--y-sat", "--y-sab"],
        "agent.html": ["--y-sab"],
        "community.html": ["--y-sab"],
        "index.html": ["--y-sab"],
        "stitch.html": ["--y-sab"],
        "player.html": ["--y-sat", "--y-sab"],
        "auth.html": ["--y-sat"],
        "gate.html": ["--y-sat", "--y-sab"],
    }
    for name, tokens in page_checks.items():
        txt = _read(os.path.join(SITE, name))
        for tok in tokens:
            assert tok in txt, f"{name} missing {tok}"
    print("  -> PASS: CSS safe-area vars and iframe bridge verified")


def test_js_syntax():
    shell_path = os.path.join(SITE, "yexi_shell.js")
    r = subprocess.run(["node", "--check", shell_path], capture_output=True, text=True)
    assert r.returncode == 0, f"yexi_shell.js syntax error: {r.stderr}"

    m_html = _read(os.path.join(SITE, "m.html"))
    blocks = re.findall(r"<script[^>]*>(.*?)</script>", m_html, re.S | re.I)
    assert blocks, "m.html has no inline script"
    with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tf:
        tf.write("\n;\n".join(blocks))
        tmp_path = tf.name
    try:
        r2 = subprocess.run(["node", "--check", tmp_path], capture_output=True, text=True)
        assert r2.returncode == 0, f"m.html inline JS syntax error: {r2.stderr}"
    finally:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
    print("  -> PASS: node --check passed for yexi_shell.js and m.html inline JS")


def test_android_shell_if_present():
    if not os.path.isdir(APP):
        print("  -> SKIP: local app/ directory not present")
        return

    cap = json.loads(_read(os.path.join(APP, "capacitor.config.json")))
    assert cap.get("android", {}).get("backgroundColor") == "#07050d"
    sb = cap.get("plugins", {}).get("SystemBars", {})
    assert sb.get("insetsHandling") == "disable", f"unexpected SystemBars.insetsHandling: {sb}"
    assert sb.get("style") == "DARK", f"unexpected SystemBars.style: {sb}"

    styles_path = os.path.join(APP, "android", "app", "src", "main", "res", "values", "styles.xml")
    root = ET.parse(styles_path).getroot()
    styles = {el.attrib["name"]: el for el in root.findall("style")}
    no_bar = styles["AppTheme.NoActionBar"]
    assert no_bar.attrib["parent"] == "Theme.AppCompat.NoActionBar"
    nb_items = {el.attrib["name"]: (el.text or "").strip() for el in no_bar.findall("item")}
    assert nb_items.get("android:statusBarColor") == "@android:color/transparent"
    assert nb_items.get("android:navigationBarColor") == "@android:color/transparent"
    assert nb_items.get("android:windowLightStatusBar") == "false"

    launch = styles["AppTheme.NoActionBarLaunch"]
    ln_items = {el.attrib["name"]: (el.text or "").strip() for el in launch.findall("item")}
    assert ln_items.get("windowSplashScreenBackground") == "#07050d"
    assert ln_items.get("postSplashScreenTheme") == "@style/AppTheme.NoActionBar"

    java = _read(
        os.path.join(
            APP, "android", "app", "src", "main", "java", "com", "yexi", "nightrest", "MainActivity.java"
        )
    )
    for required in [
        "setDecorFitsSystemWindows(window, false)",
        "setAppearanceLightStatusBars(false)",
        "setAppearanceLightNavigationBars(false)",
        "PARTIAL_WAKE_LOCK",
        "__yexiApplySafeInsets",
        "return windowInsets;",
    ]:
        assert required in java, f"MainActivity.java missing: {required}"
    print("  -> PASS: Android Capacitor shell edge-to-edge config verified")


def main():
    test_html_viewport_and_theme_color()
    test_safe_area_css_and_bridge()
    test_js_syntax()
    test_android_shell_if_present()
    print("ALL FULLSCREEN SAFE-AREA TESTS PASSED")


if __name__ == "__main__":
    main()
