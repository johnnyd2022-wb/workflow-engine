package nz.bize.app;

import android.Manifest;
import android.content.*;
import android.content.pm.PackageManager;
import android.graphics.Color;
import android.net.Uri;
import android.os.*;
import android.print.*;
import android.provider.MediaStore;
import android.util.Base64;
import android.view.*;
import android.webkit.*;
import android.webkit.CookieManager;
import android.widget.*;
import androidx.activity.*;
import androidx.activity.result.*;
import androidx.activity.result.contract.ActivityResultContracts.*;
import androidx.browser.customtabs.CustomTabsIntent;
import androidx.core.content.FileProvider;
import androidx.core.graphics.Insets;
import androidx.core.view.*;
import androidx.webkit.*;
import java.io.*;
import java.net.HttpURLConnection;
import java.net.URL;
import java.util.*;
import java.util.concurrent.*;
import org.json.JSONObject;

/** Biz-E's own pages in a WebView, plus the phone features a WebView leaves to its app. */
public final class MainActivity extends ComponentActivity {
    // Runs before the page's scripts, on our own origin only. A WebView has no window.print and hides a blob's file name.
    static final String BRIDGE = "(()=>{if(window!==top||!window.bizeApp)return;"
        + "window.print=()=>bizeApp.postMessage(JSON.stringify({do:'print',name:document.title}));"
        // Biz-E's security policy blocks fetch(blob:), so keep each blob as the page makes its address.
        + "const made=new Map(),make=URL.createObjectURL,drop=URL.revokeObjectURL;"
        + "URL.createObjectURL=b=>{const u=make.call(URL,b);if(b instanceof Blob)made.set(u,b);return u};"
        + "URL.revokeObjectURL=u=>{made.delete(u);drop.call(URL,u)};"
        + "const save=a=>{const b=made.get(a.href);if(!b)return;const f=new FileReader();f.onload=()=>bizeApp.postMessage(JSON.stringify({do:'save',name:a.download||'biz-e-file',type:b.type,data:f.result.split(',')[1]||''}));f.readAsDataURL(b)};"
        + "const ours=a=>a&&a.href.startsWith('blob:')&&a.hasAttribute('download');"
        + "const click=HTMLAnchorElement.prototype.click;HTMLAnchorElement.prototype.click=function(){ours(this)?save(this):click.call(this)};"
        + "addEventListener('click',e=>{const a=e.target.closest&&e.target.closest('a');if(ours(a)){e.preventDefault();save(a)}},true)})()";

    static final Set<String> FINISH = Set.of("/auth/google/callback", "/crm/xero/callback"); // app/features/phone_app

    WebView web;
    View offline;
    ValueCallback<Uri[]> picking;
    Uri photo;
    PermissionRequest camera;
    WebChromeClient.FileChooserParams photoAsk;
    final ExecutorService io = Executors.newSingleThreadExecutor();

    final ActivityResultLauncher<Intent> pick = registerForActivityResult(new StartActivityForResult(), r ->
        picked(WebChromeClient.FileChooserParams.parseResult(r.getResultCode(), r.getData())));
    final ActivityResultLauncher<Uri> shoot = registerForActivityResult(new TakePicture(), ok ->
        picked(ok ? new Uri[]{photo} : null));
    final ActivityResultLauncher<String> askCamera = registerForActivityResult(new RequestPermission(), this::cameraAnswered);

    static boolean ours(Uri u) { return BuildConfig.HOME.equals(u.getScheme() + "://" + u.getEncodedAuthority()); }
    static boolean staysInApp(Uri u) {
        return ours(u) || "https".equals(u.getScheme()) && !BuildConfig.SIGN_IN_HOST.isEmpty() && BuildConfig.SIGN_IN_HOST.equals(u.getHost());
    }

    @Override protected void onCreate(Bundle state) {
        super.onCreate(state);
        EdgeToEdge.enable(this, SystemBarStyle.dark(Color.TRANSPARENT), SystemBarStyle.dark(Color.TRANSPARENT));
        FrameLayout root = new FrameLayout(this);
        root.setBackgroundColor(getColor(R.color.shell));
        ViewCompat.setOnApplyWindowInsetsListener(root, (v, i) -> {
            Insets b = i.getInsets(WindowInsetsCompat.Type.systemBars() | WindowInsetsCompat.Type.displayCutout() | WindowInsetsCompat.Type.ime());
            v.setPadding(b.left, b.top, b.right, b.bottom);
            return WindowInsetsCompat.CONSUMED;
        });
        web = new WebView(this);
        root.addView(web);
        root.addView(offline = offlineScreen());
        setContentView(root);
        configure();
        getOnBackPressedDispatcher().addCallback(this, new OnBackPressedCallback(true) {
            @Override public void handleOnBackPressed() {
                if (offline.getVisibility() != View.VISIBLE && web.canGoBack()) web.goBack(); else moveTaskToBack(true);
            }
        });
        String finish = state == null ? finishing(getIntent()) : null;
        if (finish != null) web.loadUrl(finish);
        else if (state == null || web.restoreState(state) == null) web.loadUrl(BuildConfig.HOME + "/");
    }

    /** Google or Xero is done in the browser. The answer only works with the session in this app, which checks it. */
    @Override protected void onNewIntent(Intent i) {
        super.onNewIntent(i);
        String finish = finishing(i);
        if (finish != null) web.loadUrl(finish);
    }
    static String finishing(Intent i) {
        Uri u = i.getData();
        if (u == null || !"bize".equals(u.getScheme()) || !"finish".equals(u.getHost()) || !FINISH.contains(String.valueOf(u.getEncodedPath()))) return null;
        return BuildConfig.HOME + u.getEncodedPath() + "?" + u.getEncodedQuery();
    }

    void configure() {
        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setAllowFileAccess(false);
        s.setAllowContentAccess(false);
        s.setSupportMultipleWindows(true);
        s.setMediaPlaybackRequiresUserGesture(false); // the barcode preview starts by itself
        s.setUserAgentString(s.getUserAgentString() + " BizEApp/" + BuildConfig.VERSION_NAME + " (" + getPackageName() + ")");
        CookieManager.getInstance().setAcceptThirdPartyCookies(web, false);
        if (WebViewFeature.isFeatureSupported(WebViewFeature.WEB_AUTHENTICATION))
            WebSettingsCompat.setWebAuthenticationSupport(s, WebSettingsCompat.WEB_AUTHENTICATION_SUPPORT_FOR_APP);
        Set<String> origin = Set.of(BuildConfig.HOME);
        if (WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER) && WebViewFeature.isFeatureSupported(WebViewFeature.DOCUMENT_START_SCRIPT)) {
            WebViewCompat.addWebMessageListener(web, "bizeApp", origin, (v, m, from, main, reply) -> { if (main) onBridge(m.getData()); });
            WebViewCompat.addDocumentStartJavaScript(web, BRIDGE, origin);
        }
        web.setDownloadListener((url, agent, disposition, type, size) -> { if (ours(Uri.parse(url))) download(url, agent, disposition, type); });
        web.setWebViewClient(new WebViewClient() {
            @Override public boolean shouldOverrideUrlLoading(WebView v, WebResourceRequest r) {
                if (!r.isForMainFrame() || staysInApp(r.getUrl())) return false;
                outside(r.getUrl());
                return true;
            }
            boolean failed;
            @Override public void onPageStarted(WebView v, String url, android.graphics.Bitmap icon) { failed = false; }
            @Override public void onReceivedError(WebView v, WebResourceRequest r, WebResourceError e) {
                if (r.isForMainFrame()) { failed = true; offline.setVisibility(View.VISIBLE); }
            }
            @Override public void onPageFinished(WebView v, String url) { if (!failed) offline.setVisibility(View.GONE); }
            @Override public boolean onRenderProcessGone(WebView v, RenderProcessGoneDetail d) { recreate(); return true; }
        });
        web.setWebChromeClient(new WebChromeClient() {
            @Override public boolean onCreateWindow(WebView v, boolean dialog, boolean gesture, Message out) {
                if (!gesture) return false;
                WebView catcher = new WebView(MainActivity.this); // only learns the address, never shows it
                catcher.setWebViewClient(new WebViewClient() {
                    @Override public boolean shouldOverrideUrlLoading(WebView c, WebResourceRequest r) {
                        if (staysInApp(r.getUrl())) web.loadUrl(r.getUrl().toString()); else outside(r.getUrl());
                        c.post(c::destroy);
                        return true;
                    }
                });
                ((WebView.WebViewTransport) out.obj).setWebView(catcher);
                out.sendToTarget();
                return true;
            }
            @Override public void onPermissionRequest(PermissionRequest r) {
                boolean video = Arrays.equals(r.getResources(), new String[]{PermissionRequest.RESOURCE_VIDEO_CAPTURE});
                if (!video || !ours(r.getOrigin())) { r.deny(); return; }
                if (hasCamera()) { r.grant(r.getResources()); return; }
                camera = r;
                askCamera.launch(Manifest.permission.CAMERA);
            }
            @Override public boolean onShowFileChooser(WebView v, ValueCallback<Uri[]> cb, FileChooserParams p) {
                picked(null);
                picking = cb;
                if (p.isCaptureEnabled()) {
                    photoAsk = p;
                    if (hasCamera()) takePhoto(); else askCamera.launch(Manifest.permission.CAMERA);
                } else choose(p);
                return true;
            }
        });
    }

    boolean hasCamera() { return checkSelfPermission(Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED; }
    void cameraAnswered(boolean yes) {
        if (camera != null) { if (yes) camera.grant(camera.getResources()); else camera.deny(); camera = null; }
        if (photoAsk != null) { if (yes) takePhoto(); else choose(photoAsk); photoAsk = null; }
    }
    void takePhoto() {
        photoAsk = null;
        File dir = new File(getCacheDir(), "photos");
        dir.mkdirs();
        for (File old : Objects.requireNonNullElse(dir.listFiles(), new File[0])) // already sent to Biz-E
            if (old.lastModified() < System.currentTimeMillis() - 86_400_000L) old.delete();
        photo = FileProvider.getUriForFile(this, getPackageName() + ".files", new File(dir, "photo-" + System.currentTimeMillis() + ".jpg"));
        try { shoot.launch(photo); } catch (ActivityNotFoundException e) { picked(null); say("No camera app on this phone"); }
    }
    void choose(WebChromeClient.FileChooserParams p) {
        Intent i = new Intent(Intent.ACTION_OPEN_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE).setType("*/*")
            .putExtra(Intent.EXTRA_ALLOW_MULTIPLE, p.getMode() == WebChromeClient.FileChooserParams.MODE_OPEN_MULTIPLE);
        String[] types = Arrays.stream(p.getAcceptTypes()).filter(t -> t.contains("/")).toArray(String[]::new);
        if (types.length > 0) i.putExtra(Intent.EXTRA_MIME_TYPES, types);
        try { pick.launch(i); } catch (ActivityNotFoundException e) { picked(null); }
    }
    void picked(Uri[] files) { if (picking != null) picking.onReceiveValue(files); picking = null; }

    void outside(Uri u) {
        try {
            if ("https".equals(u.getScheme()) || "http".equals(u.getScheme())) new CustomTabsIntent.Builder().build().launchUrl(this, u);
            else if (Set.of("mailto", "tel").contains(String.valueOf(u.getScheme()))) startActivity(new Intent(Intent.ACTION_VIEW, u));
        } catch (ActivityNotFoundException e) { say("Nothing on this phone can open that link"); }
    }

    void onBridge(String text) {
        try {
            JSONObject m = new JSONObject(text);
            if ("print".equals(m.getString("do"))) {
                String name = m.optString("name", "Biz-E");
                getSystemService(PrintManager.class).print(name, web.createPrintDocumentAdapter(name), new PrintAttributes.Builder().build());
            } else {
                byte[] data = Base64.decode(m.getString("data"), Base64.DEFAULT);
                io.execute(() -> save(m.optString("name"), m.optString("type"), new ByteArrayInputStream(data)));
            }
        } catch (Exception e) { say("That did not work. Please try again."); }
    }

    void download(String url, String agent, String disposition, String type) {
        String cookies = CookieManager.getInstance().getCookie(url);
        io.execute(() -> {
            try {
                HttpURLConnection c = (HttpURLConnection) new URL(url).openConnection();
                c.setInstanceFollowRedirects(false); // the session cookie goes to our own address and nowhere else
                c.setRequestProperty("Cookie", cookies);
                c.setRequestProperty("User-Agent", agent);
                if (c.getResponseCode() != 200) throw new IOException("HTTP " + c.getResponseCode());
                save(URLUtil.guessFileName(url, disposition, type), type, c.getInputStream());
            } catch (IOException e) { say("Download failed. Please try again."); }
        });
    }

    void save(String name, String type, InputStream from) {
        ContentValues v = new ContentValues();
        v.put(MediaStore.Downloads.DISPLAY_NAME, name);
        v.put(MediaStore.Downloads.MIME_TYPE, type.split(";")[0]);
        v.put(MediaStore.Downloads.IS_PENDING, 1);
        ContentResolver r = getContentResolver();
        Uri file = r.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, v);
        try (InputStream in = from; OutputStream out = r.openOutputStream(file)) {
            byte[] b = new byte[65536];
            for (int n; (n = in.read(b)) > 0; ) out.write(b, 0, n);
        } catch (IOException e) { r.delete(file, null, null); say("Download failed. Please try again."); return; }
        v.clear();
        v.put(MediaStore.Downloads.IS_PENDING, 0);
        r.update(file, v, null, null);
        say("Saved to Downloads: " + name);
        if (type.startsWith("application/pdf")) runOnUiThread(() -> { // a WebView cannot show a PDF
            try { startActivity(new Intent(Intent.ACTION_VIEW).setDataAndType(file, "application/pdf").addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)); }
            catch (ActivityNotFoundException ignored) { }
        });
    }

    View offlineScreen() {
        LinearLayout box = new LinearLayout(this);
        box.setOrientation(LinearLayout.VERTICAL);
        box.setGravity(Gravity.CENTER);
        box.setPadding(64, 0, 64, 0);
        box.setBackgroundColor(getColor(R.color.shell));
        TextView t = new TextView(this);
        t.setText("Can't reach Biz-E\n\nCheck your connection, then try again.\n");
        t.setTextSize(18);
        t.setGravity(Gravity.CENTER);
        Button b = new Button(this);
        b.setText("Try again");
        b.setOnClickListener(v -> web.reload()); // the screen goes when a page arrives
        box.addView(t);
        box.addView(b, new LinearLayout.LayoutParams(-2, -2));
        box.setVisibility(View.GONE);
        return box;
    }

    void say(String text) { runOnUiThread(() -> Toast.makeText(this, text, Toast.LENGTH_LONG).show()); }
    @Override protected void onSaveInstanceState(Bundle out) { super.onSaveInstanceState(out); web.saveState(out); }
    @Override protected void onPause() { super.onPause(); CookieManager.getInstance().flush(); }
    @Override protected void onDestroy() { picked(null); io.shutdown(); web.destroy(); super.onDestroy(); }
}
