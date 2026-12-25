package com.yexi.nightrest;

import android.graphics.Color;
import android.graphics.drawable.ColorDrawable;
import android.os.Build;
import android.os.Bundle;
import android.os.PowerManager;
import android.view.View;
import android.view.ViewParent;
import android.view.Window;
import android.view.WindowManager;
import android.webkit.WebView;

import androidx.core.graphics.Insets;
import androidx.core.view.ViewCompat;
import androidx.core.view.WindowCompat;
import androidx.core.view.WindowInsetsCompat;
import androidx.core.view.WindowInsetsControllerCompat;

import com.getcapacitor.BridgeActivity;
import com.getcapacitor.WebViewListener;

public class MainActivity extends BridgeActivity {
    private static final int NIGHT_BG_COLOR = 0xFF07050D;

    private PowerManager.WakeLock wakeLock;
    private int safeTop = 0;
    private int safeBottom = 0;
    private int safeLeft = 0;
    private int safeRight = 0;

    @Override
    public void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        applyEdgeToEdge();
        bindSafeAreaListener();

        if (getBridge() != null) {
            WebView webView = getBridge().getWebView();
            if (webView != null) {
                webView.setBackgroundColor(NIGHT_BG_COLOR);
                webView.setPadding(0, 0, 0, 0);
            }
            getBridge().addWebViewListener(new WebViewListener() {
                @Override
                public void onPageLoaded(WebView webView) {
                    pushSafeInsetsToWebView();
                }
            });
        }

        ViewCompat.requestApplyInsets(getWindow().getDecorView());

        // 锁屏助眠时，屏幕会关闭但用户还要继续听声音。
        // PARTIAL_WAKE_LOCK 让 CPU 保持运行，避免系统休眠把音频掐断。
        // 只在应用内部持有，不点亮屏幕，耗电极低。
        PowerManager pm = (PowerManager) getSystemService(POWER_SERVICE);
        if (pm != null) {
            wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "yexi:sleep-playback");
            wakeLock.setReferenceCounted(false);
            wakeLock.acquire();
        }
    }

    @Override
    public void onWindowFocusChanged(boolean hasFocus) {
        super.onWindowFocusChanged(hasFocus);
        if (hasFocus) {
            applyEdgeToEdge();
            pushSafeInsetsToWebView();
        }
    }

    private void applyEdgeToEdge() {
        Window window = getWindow();
        if (window == null) return;

        WindowCompat.setDecorFitsSystemWindows(window, false);
        window.setBackgroundDrawable(new ColorDrawable(NIGHT_BG_COLOR));
        window.setStatusBarColor(Color.TRANSPARENT);
        window.setNavigationBarColor(Color.TRANSPARENT);

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            window.setStatusBarContrastEnforced(false);
            window.setNavigationBarContrastEnforced(false);
        }

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
            WindowManager.LayoutParams lp = window.getAttributes();
            lp.layoutInDisplayCutoutMode = Build.VERSION.SDK_INT >= Build.VERSION_CODES.R
                    ? WindowManager.LayoutParams.LAYOUT_IN_DISPLAY_CUTOUT_MODE_ALWAYS
                    : WindowManager.LayoutParams.LAYOUT_IN_DISPLAY_CUTOUT_MODE_SHORT_EDGES;
            window.setAttributes(lp);
        }

        WindowInsetsControllerCompat controller = WindowCompat.getInsetsController(window, window.getDecorView());
        if (controller != null) {
            controller.setAppearanceLightStatusBars(false);
            controller.setAppearanceLightNavigationBars(false);
        }
    }

    private void bindSafeAreaListener() {
        Window window = getWindow();
        if (window == null) return;

        View decorView = window.getDecorView();
        ViewCompat.setOnApplyWindowInsetsListener(decorView, (view, windowInsets) -> {
            Insets bars = windowInsets.getInsets(
                    WindowInsetsCompat.Type.systemBars() | WindowInsetsCompat.Type.displayCutout()
            );
            float density = getResources().getDisplayMetrics().density;
            if (density <= 0f) density = 1f;

            safeTop = Math.max(0, Math.round(bars.top / density));
            safeBottom = Math.max(0, Math.round(bars.bottom / density));
            safeLeft = Math.max(0, Math.round(bars.left / density));
            safeRight = Math.max(0, Math.round(bars.right / density));

            if (getBridge() != null) {
                WebView webView = getBridge().getWebView();
                if (webView != null) {
                    webView.setPadding(0, 0, 0, 0);
                    ViewParent parent = webView.getParent();
                    if (parent instanceof View) {
                        ((View) parent).setPadding(0, 0, 0, 0);
                    }
                }
            }

            pushSafeInsetsToWebView();
            return windowInsets;
        });
    }

    private void pushSafeInsetsToWebView() {
        if (getBridge() == null) return;
        final WebView webView = getBridge().getWebView();
        if (webView == null) return;

        final int t = safeTop;
        final int b = safeBottom;
        final int l = safeLeft;
        final int r = safeRight;
        final String js = "(function(){"
                + "var ins={top:" + t + ",bottom:" + b + ",left:" + l + ",right:" + r + "};"
                + "window.__yexiSafeInsets=ins;"
                + "var s=document.documentElement&&document.documentElement.style;"
                + "if(s){"
                + "s.setProperty('--yexi-sat','" + t + "px');"
                + "s.setProperty('--yexi-sab','" + b + "px');"
                + "s.setProperty('--yexi-sal','" + l + "px');"
                + "s.setProperty('--yexi-sar','" + r + "px');"
                + "}"
                + "if(typeof window.__yexiApplySafeInsets==='function'){"
                + "window.__yexiApplySafeInsets(" + t + "," + b + "," + l + "," + r + ");"
                + "}"
                + "})();";

        webView.post(() -> webView.evaluateJavascript(js, null));
    }

    @Override
    public void onDestroy() {
        // 应用真正退出时释放，避免一直占用
        if (wakeLock != null && wakeLock.isHeld()) {
            wakeLock.release();
        }
        super.onDestroy();
    }
}
