package com.bubblepost.pet

import android.Manifest
import android.annotation.SuppressLint
import android.content.ActivityNotFoundException
import android.content.ContentValues
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Bitmap
import android.net.Uri
import android.net.http.SslError
import android.os.Build
import android.provider.MediaStore
import android.view.View
import android.view.ViewGroup
import android.webkit.CookieManager
import android.webkit.JsResult
import android.webkit.ServiceWorkerClient
import android.webkit.ServiceWorkerController
import android.webkit.SslErrorHandler
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebSettings
import android.webkit.WebStorage
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.FrameLayout
import android.widget.ProgressBar
import android.widget.TextView
import java.io.ByteArrayInputStream
import java.io.IOException
import java.util.concurrent.Executors
import org.json.JSONObject

class PanelController(
    private val activity: MainActivity,
    val connection: ConnectionConfig,
    container: FrameLayout,
    private val progressBar: ProgressBar,
    private val errorLayout: View,
    private val errorMessage: TextView,
) {
    private var lastSuccessfulUrl: String? = null
    private var pageFailed = false
    private var destroyed = false
    private var loadGeneration = 0
    @Volatile private var qqBridgeEnabled = false
    @Volatile private var pendingQRCode: ByteArray? = null
    private val targetCheckExecutor = Executors.newSingleThreadExecutor()

    val webView: WebView = WebView(activity)

    init {
        configureWebView()
        container.addView(
            webView,
            FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT,
            ),
        )
        loadAfterTargetCheck(connection.overviewUrl)
    }

    @SuppressLint("SetJavaScriptEnabled")
    private fun configureWebView() {
        WebView.setWebContentsDebuggingEnabled(false)
        webView.settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true
            databaseEnabled = false
            saveFormData = false
            loadsImagesAutomatically = true
            allowFileAccess = false
            allowContentAccess = false
            setAllowFileAccessFromFileURLs(false)
            setAllowUniversalAccessFromFileURLs(false)
            mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
            safeBrowsingEnabled = true
            javaScriptCanOpenWindowsAutomatically = false
            setSupportMultipleWindows(false)
            mediaPlaybackRequiresUserGesture = true
            setGeolocationEnabled(false)
            builtInZoomControls = false
            displayZoomControls = false
        }
        CookieManager.getInstance().setAcceptCookie(false)
        CookieManager.getInstance().setAcceptThirdPartyCookies(webView, false)
        webView.addJavascriptInterface(QQLoginBridge(), "BubblePostAndroid")
        webView.webViewClient = PanelWebViewClient()
        webView.webChromeClient = PanelWebChromeClient()
        ServiceWorkerController.getInstance().setServiceWorkerClient(object : ServiceWorkerClient() {
            override fun shouldInterceptRequest(request: WebResourceRequest?): WebResourceResponse? {
                request ?: return null
                return if (OriginPolicy.isSameOrigin(connection, request.url.toString())) {
                    null
                } else {
                    blockedResponse()
                }
            }
        })
    }

    private fun loadAfterTargetCheck(url: String) {
        val generation = ++loadGeneration
        errorLayout.visibility = View.GONE
        progressBar.visibility = View.VISIBLE
        if (connection.scheme != "http") {
            webView.loadUrl(url)
            return
        }
        if (HttpProxyGuard.hasExplicitProxy(activity, connection)) {
            showError(activity.getString(R.string.http_proxy_blocked))
            return
        }
        // 已保存或重试的 HTTP 地址也先复核；公网数字 IP 可直连，域名必须走 HTTPS。
        targetCheckExecutor.execute {
            val errorResource = try {
                HttpTargetPolicy.requireDirectTarget(connection)
                null
            } catch (_: NonDirectHttpTargetException) {
                R.string.http_target_unsupported
            } catch (_: Exception) {
                R.string.panel_network_error
            }
            activity.runOnUiThread {
                if (destroyed || generation != loadGeneration) return@runOnUiThread
                if (errorResource == null) {
                    webView.loadUrl(url)
                } else {
                    showError(activity.getString(errorResource))
                }
            }
        }
    }

    fun retry() {
        if (destroyed) return
        // 永远用 GET 重新读取最后一个成功页面，不自动重发 POST。
        loadAfterTargetCheck(lastSuccessfulUrl ?: connection.overviewUrl)
    }

    fun onResume() {
        if (!destroyed && qqBridgeEnabled) {
            // 只触发页面现有 GET 状态查询，绝不重放表单或密码请求。
            webView.evaluateJavascript("window.dispatchEvent(new Event('focus'));", null)
        }
    }

    fun closeOpenEditor(callback: (Boolean) -> Unit) {
        if (destroyed) {
            callback(false)
            return
        }
        val script = """
            (function() {
              let closed = false;
              document.querySelectorAll('dialog[open]').forEach(function(dialog) {
                dialog.close(); closed = true;
              });
              document.querySelectorAll('.modal.show').forEach(function(modal) {
                if (typeof closeModal === 'function') closeModal(modal.id);
                else modal.classList.remove('show');
                closed = true;
              });
              if (closed) document.body.style.overflow = '';
              return closed;
            })();
        """.trimIndent()
        webView.evaluateJavascript(script) { result -> callback(result == "true") }
    }

    fun goBack() = webView.goBack()
    fun canGoBack(): Boolean = webView.canGoBack()

    fun destroy(clearWebData: Boolean) {
        if (destroyed) return
        destroyed = true
        qqBridgeEnabled = false
        pendingQRCode = null
        loadGeneration++
        targetCheckExecutor.shutdownNow()
        activity.cancelFileChooser()
        webView.removeJavascriptInterface("BubblePostAndroid")
        webView.stopLoading()
        (webView.parent as? ViewGroup)?.removeView(webView)
        webView.clearHistory()
        webView.clearFormData()
        webView.clearCache(true)
        if (clearWebData) {
            WebStorage.getInstance().deleteAllData()
            CookieManager.getInstance().removeAllCookies(null)
        }
        webView.destroy()
    }

    private fun decorateSettingsPage(url: String) {
        if (Uri.parse(url).path != "/settings") return
        val summary = activity.getString(
            R.string.endpoint_format,
            connection.scheme.uppercase(),
            connection.displayHost,
            connection.port,
        )
        val script = """
            (function() {
              const card = document.getElementById('android-connection-card');
              const summary = document.getElementById('android-connection-summary');
              if (card && summary) {
                summary.textContent = ${JSONObject.quote(summary)};
                card.hidden = false;
              }
            })();
        """.trimIndent()
        webView.evaluateJavascript(script, null)
    }

    private fun saveQRCode(dataUrl: String): String {
        if (!qqBridgeEnabled || destroyed) return activity.getString(R.string.qq_bridge_unavailable)
        val bytes = try {
            QRCodeImage.decodeDataUrl(dataUrl)
        } catch (_: Exception) {
            return activity.getString(R.string.qq_qr_invalid)
        }
        if (Build.VERSION.SDK_INT < 29 && activity.checkSelfPermission(Manifest.permission.WRITE_EXTERNAL_STORAGE) != PackageManager.PERMISSION_GRANTED) {
            pendingQRCode = bytes
            activity.runOnUiThread {
                if (!destroyed) activity.requestPermissions(arrayOf(Manifest.permission.WRITE_EXTERNAL_STORAGE), QR_PERMISSION_REQUEST)
            }
            return activity.getString(R.string.qq_storage_permission_required)
        }
        return writeQRCode(bytes)
    }

    private fun writeQRCode(bytes: ByteArray): String {
        val values = ContentValues().apply {
            put(MediaStore.Images.Media.DISPLAY_NAME, "BubblePost-QQ-login-${System.currentTimeMillis()}.png")
            put(MediaStore.Images.Media.MIME_TYPE, "image/png")
            if (Build.VERSION.SDK_INT >= 29) {
                put(MediaStore.Images.Media.RELATIVE_PATH, "Pictures/BubblePost")
                put(MediaStore.Images.Media.IS_PENDING, 1)
            }
        }
        var uri: Uri? = null
        return try {
            uri = activity.contentResolver.insert(MediaStore.Images.Media.EXTERNAL_CONTENT_URI, values)
                ?: throw IOException("MediaStore insert failed")
            activity.contentResolver.openOutputStream(uri!!, "w")?.use { it.write(bytes) }
                ?: throw IOException("MediaStore open failed")
            if (Build.VERSION.SDK_INT >= 29) {
                val ready = ContentValues().apply { put(MediaStore.Images.Media.IS_PENDING, 0) }
                activity.contentResolver.update(uri!!, ready, null, null)
            }
            activity.getString(R.string.qq_qr_saved)
        } catch (_: Exception) {
            uri?.let { runCatching { activity.contentResolver.delete(it, null, null) } }
            activity.getString(R.string.qq_qr_save_failed)
        }
    }

    internal fun onStoragePermissionResult(granted: Boolean) {
        val bytes = pendingQRCode
        pendingQRCode = null
        if (!granted || bytes == null || destroyed) {
            activity.showMessage(activity.getString(R.string.qq_qr_save_failed))
            return
        }
        targetCheckExecutor.execute {
            val message = writeQRCode(bytes)
            activity.runOnUiThread { if (!destroyed) activity.showMessage(message) }
        }
    }

    private fun openQQ(): Boolean {
        if (!qqBridgeEnabled || destroyed) return false
        val intent = try {
            activity.packageManager.getLaunchIntentForPackage(QQ_PACKAGE)
        } catch (_: SecurityException) {
            null
        } ?: return false
        activity.runOnUiThread {
            try {
                intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                activity.startActivity(intent)
            } catch (_: ActivityNotFoundException) {
                activity.showMessage(activity.getString(R.string.qq_open_failed))
            } catch (_: SecurityException) {
                activity.showMessage(activity.getString(R.string.qq_open_failed))
            }
        }
        return true
    }

    private inner class QQLoginBridge {
        @android.webkit.JavascriptInterface
        fun saveQRCode(dataUrl: String): String = this@PanelController.saveQRCode(dataUrl)

        @android.webkit.JavascriptInterface
        fun openQQ(): Boolean = this@PanelController.openQQ()
    }

    private fun showError(message: String) {
        if (destroyed) return
        pageFailed = true
        progressBar.visibility = View.GONE
        errorMessage.text = message
        errorLayout.visibility = View.VISIBLE
    }

    private fun openExternal(rawUrl: String) {
        val intent = Intent(Intent.ACTION_VIEW, Uri.parse(rawUrl)).apply {
            addCategory(Intent.CATEGORY_BROWSABLE)
        }
        try {
            // 只传递页面原有的站外地址，不读取或附加 connection.token。
            activity.startActivity(intent)
        } catch (_: ActivityNotFoundException) {
            activity.showMessage(activity.getString(R.string.panel_external_browser_unavailable))
        } catch (_: SecurityException) {
            activity.showMessage(activity.getString(R.string.panel_external_browser_unavailable))
        }
    }

    private inner class PanelWebViewClient : WebViewClient() {
        override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
            val rawUrl = request.url.toString()
            if (request.isForMainFrame && OriginPolicy.isQQVerificationRequest(connection, rawUrl)) {
                openExternal(rawUrl)
                return true
            }
            if (OriginPolicy.isConnectionSettingsRequest(connection, rawUrl)) {
                activity.openConnectionSettings()
                return true
            }
            if (OriginPolicy.isAllowedNavigation(connection, rawUrl)) return false
            if (request.isForMainFrame && OriginPolicy.shouldOpenExternally(connection, rawUrl)) {
                openExternal(rawUrl)
            } else {
                activity.showMessage(activity.getString(R.string.panel_external_blocked))
            }
            return true
        }

        override fun shouldInterceptRequest(view: WebView, request: WebResourceRequest): WebResourceResponse? {
            return if (OriginPolicy.isSameOrigin(connection, request.url.toString())) {
                null
            } else {
                blockedResponse()
            }
        }

        override fun onPageStarted(view: WebView, url: String?, favicon: Bitmap?) {
            qqBridgeEnabled = false
            pageFailed = false
            errorLayout.visibility = View.GONE
            progressBar.progress = 0
            progressBar.visibility = View.VISIBLE
        }

        override fun onPageFinished(view: WebView, url: String?) {
            progressBar.visibility = View.GONE
            if (!pageFailed && url != null && OriginPolicy.isSameOrigin(connection, url)) {
                lastSuccessfulUrl = url
                qqBridgeEnabled = Uri.parse(url).path == "/qq"
                decorateSettingsPage(url)
            }
        }

        override fun onReceivedError(
            view: WebView,
            request: WebResourceRequest,
            error: WebResourceError,
        ) {
            if (request.isForMainFrame) {
                showError(activity.getString(R.string.panel_network_error))
            }
        }

        override fun onReceivedHttpError(
            view: WebView,
            request: WebResourceRequest,
            errorResponse: WebResourceResponse,
        ) {
            if (!request.isForMainFrame) return
            val message = if (errorResponse.statusCode == 403) {
                activity.getString(R.string.panel_token_error)
            } else {
                activity.getString(R.string.panel_http_error, errorResponse.statusCode)
            }
            showError(message)
        }

        override fun onReceivedSslError(view: WebView, handler: SslErrorHandler, error: SslError) {
            handler.cancel()
            showError(activity.getString(R.string.panel_certificate_error))
        }

        override fun onFormResubmission(view: WebView, dontResend: android.os.Message, resend: android.os.Message) {
            dontResend.sendToTarget()
            showError(activity.getString(R.string.panel_network_error))
        }
    }

    private inner class PanelWebChromeClient : WebChromeClient() {
        override fun onProgressChanged(view: WebView, newProgress: Int) {
            progressBar.progress = newProgress
            if (newProgress == 100 && !pageFailed) progressBar.visibility = View.GONE
        }

        override fun onShowFileChooser(
            webView: WebView,
            filePathCallback: android.webkit.ValueCallback<Array<Uri>>,
            fileChooserParams: FileChooserParams,
        ): Boolean = activity.showPanelFileChooser(filePathCallback, fileChooserParams)

        override fun onJsAlert(
            view: WebView,
            url: String,
            message: String,
            result: JsResult,
        ): Boolean = activity.showPanelAlert(message, result)

        override fun onJsConfirm(
            view: WebView,
            url: String,
            message: String,
            result: JsResult,
        ): Boolean = activity.showPanelConfirmation(message, result)

        override fun onGeolocationPermissionsShowPrompt(
            origin: String,
            callback: android.webkit.GeolocationPermissions.Callback,
        ) {
            callback.invoke(origin, false, false)
        }

        override fun onPermissionRequest(request: android.webkit.PermissionRequest) {
            request.deny()
        }
    }

    companion object {
        private const val QQ_PACKAGE = "com.tencent.mobileqq"
        private const val QR_PERMISSION_REQUEST = 4201
        private fun blockedResponse() = WebResourceResponse(
            "text/plain",
            "UTF-8",
            204,
            "No Content",
            emptyMap(),
            ByteArrayInputStream(ByteArray(0)),
        )
    }
}
