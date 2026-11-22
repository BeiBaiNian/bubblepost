package com.bubblepost.pet

import android.app.Activity
import android.app.AlertDialog
import android.content.ActivityNotFoundException
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.provider.OpenableColumns
import android.view.View
import android.view.WindowInsets
import android.webkit.JsResult
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.widget.Button
import android.widget.FrameLayout
import android.widget.Toast
import java.io.InputStream
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicBoolean
import kotlin.math.max

class MainActivity : Activity() {
    private lateinit var content: FrameLayout
    private lateinit var credentials: CredentialStore
    private lateinit var app: BubblePostApp

    private var connectionForm: ConnectionFormController? = null
    private var panelController: PanelController? = null
    private var panelView: View? = null
    private var showingPanel = false
    private var connectionExitOnBack = false
    private var backInProgress = false
    private var filePathCallback: ValueCallback<Array<Uri>>? = null
    private val fileValidationExecutor = Executors.newCachedThreadPool()
    @Volatile
    private var activeFileValidation: FileValidationRequest? = null

    override fun onResume() {
        super.onResume()
        panelController?.onResume()
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        app = application as BubblePostApp
        credentials = CredentialStore(this)
        setContentView(R.layout.activity_main)
        content = findViewById(R.id.content)
        configureSystemBars(findViewById(R.id.main_root))

        val session = app.sessionConnection
        if (session != null) {
            showPanel(session)
            return
        }
        when (val saved = credentials.load()) {
            is CredentialLoadResult.Found -> {
                app.sessionConnection = saved.config
                app.sessionRemembered = true
                showPanel(saved.config)
            }
            CredentialLoadResult.Invalid -> {
                showConnection(message = getString(R.string.credential_load_failed))
            }
            CredentialLoadResult.Missing -> showConnection()
        }
    }

    private fun showConnection(
        preservePanel: Boolean = false,
        initial: ConnectionConfig? = null,
        message: String? = null,
        exitOnBack: Boolean = false,
    ) {
        connectionForm?.close()
        showingPanel = false
        connectionExitOnBack = exitOnBack
        val existingPanel = panelController
        if (!preservePanel && existingPanel != null) destroyPanel(clearWebData = true)
        content.removeAllViews()
        val view = layoutInflater.inflate(R.layout.connection_view, content, false)
        content.addView(view)
        val current = initial ?: existingPanel?.connection
        connectionForm = ConnectionFormController(
            activity = this,
            view = view,
            initial = current,
            hasPanel = existingPanel != null,
            remembered = app.sessionRemembered || credentials.hasSavedConnection(),
            initialMessage = message,
            onEnter = { config, remember -> enterPanel(config, remember) },
            onReturn = { panelController?.let { showPanel(it.connection) } },
            onForget = { forgetConnection() },
        )
    }

    private fun enterPanel(config: ConnectionConfig, remember: Boolean) {
        val saveSucceeded = if (remember) credentials.save(config) else {
            credentials.clear()
            true
        }
        app.sessionConnection = config
        app.sessionRemembered = remember && saveSucceeded
        showPanel(config)
        if (!saveSucceeded) showMessage(getString(R.string.credential_save_failed))
    }

    private fun showPanel(config: ConnectionConfig) {
        connectionForm?.close()
        connectionForm = null
        val existing = panelController
        if (existing != null && existing.connection != config) destroyPanel(clearWebData = true)

        if (panelController == null) {
            val view = layoutInflater.inflate(R.layout.panel_view, content, false)
            panelView = view
            val controller = PanelController(
                activity = this,
                connection = config,
                container = view.findViewById(R.id.webview_container),
                progressBar = view.findViewById(R.id.panel_progress),
                errorLayout = view.findViewById(R.id.panel_error),
                errorMessage = view.findViewById(R.id.panel_error_message),
            )
            panelController = controller
            view.findViewById<Button>(R.id.retry_button).setOnClickListener { controller.retry() }
            view.findViewById<Button>(R.id.error_settings_button).setOnClickListener { openConnectionSettings() }
        }

        val view = panelView ?: return
        (view.parent as? FrameLayout)?.removeView(view)
        content.removeAllViews()
        content.addView(view)
        showingPanel = true
        connectionExitOnBack = false
        backInProgress = false
    }

    internal fun openConnectionSettings() {
        val controller = panelController ?: return
        showConnection(preservePanel = true, initial = controller.connection)
    }

    private fun forgetConnection() {
        credentials.clear()
        app.sessionConnection = null
        app.sessionRemembered = false
        destroyPanel(clearWebData = true)
        showConnection(message = getString(R.string.connection_forgotten))
    }

    private fun destroyPanel(clearWebData: Boolean) {
        panelController?.destroy(clearWebData)
        panelController = null
        panelView = null
        content.removeAllViews()
    }

    override fun onBackPressed() {
        if (!showingPanel) {
            val existing = panelController
            if (existing != null && !connectionExitOnBack) {
                showPanel(existing.connection)
            } else {
                // 面板首页 Back 到连接页后，再按 Back 提供退出路径。
                super.onBackPressed()
            }
            return
        }
        val controller = panelController ?: return
        if (backInProgress) return
        backInProgress = true
        controller.closeOpenEditor { closedEditor ->
            backInProgress = false
            when {
                closedEditor -> Unit
                controller.canGoBack() -> controller.goBack()
                else -> showConnection(
                    preservePanel = true,
                    initial = controller.connection,
                    exitOnBack = true,
                )
            }
        }
    }

    internal fun showMessage(message: String) {
        if (!isDestroyed) Toast.makeText(this, message, Toast.LENGTH_LONG).show()
    }

    internal fun showPanelAlert(message: String, result: JsResult): Boolean {
        val completed = AtomicBoolean(false)
        AlertDialog.Builder(this)
            .setMessage(message)
            .setPositiveButton(R.string.close) { _, _ ->
                if (completed.compareAndSet(false, true)) result.confirm()
            }
            .setOnCancelListener {
                if (completed.compareAndSet(false, true)) result.cancel()
            }
            .show()
        return true
    }

    internal fun showPanelConfirmation(message: String, result: JsResult): Boolean {
        val completed = AtomicBoolean(false)
        AlertDialog.Builder(this)
            .setMessage(message)
            .setPositiveButton(R.string.confirm) { _, _ ->
                if (completed.compareAndSet(false, true)) result.confirm()
            }
            .setNegativeButton(R.string.cancel) { _, _ ->
                if (completed.compareAndSet(false, true)) result.cancel()
            }
            .setOnCancelListener {
                if (completed.compareAndSet(false, true)) result.cancel()
            }
            .show()
        return true
    }

    internal fun showPanelFileChooser(
        callback: ValueCallback<Array<Uri>>,
        params: WebChromeClient.FileChooserParams,
    ): Boolean {
        cancelFileChooser()
        val controller = panelController
        val currentUrl = controller?.webView?.url
        if (controller == null || currentUrl == null || !OriginPolicy.isSameOrigin(controller.connection, currentUrl)) {
            callback.onReceiveValue(null)
            return true
        }
        filePathCallback = callback
        val accepted = params.acceptTypes
            .map { it.trim().lowercase() }
            .filter { it in ALLOWED_IMAGE_MIME_TYPES }
            .ifEmpty { ALLOWED_IMAGE_MIME_TYPES.toList() }
        val intent = Intent(Intent.ACTION_OPEN_DOCUMENT).apply {
            addCategory(Intent.CATEGORY_OPENABLE)
            type = "image/*"
            putExtra(Intent.EXTRA_MIME_TYPES, accepted.toTypedArray())
            putExtra(Intent.EXTRA_ALLOW_MULTIPLE, params.mode == WebChromeClient.FileChooserParams.MODE_OPEN_MULTIPLE)
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
        }
        return try {
            startActivityForResult(Intent.createChooser(intent, getString(R.string.file_chooser)), FILE_CHOOSER_REQUEST)
            true
        } catch (_: ActivityNotFoundException) {
            filePathCallback = null
            callback.onReceiveValue(null)
            showMessage(getString(R.string.file_chooser_unavailable))
            true
        }
    }

    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        super.onActivityResult(requestCode, resultCode, data)
        if (requestCode != FILE_CHOOSER_REQUEST) return
        val callback = filePathCallback ?: return
        if (resultCode != RESULT_OK || data == null) {
            filePathCallback = null
            callback.onReceiveValue(null)
            return
        }
        val uris = mutableListOf<Uri>()
        data.data?.let(uris::add)
        data.clipData?.let { clip ->
            for (index in 0 until clip.itemCount) uris.add(clip.getItemAt(index).uri)
        }
        if (uris.isEmpty()) {
            filePathCallback = null
            callback.onReceiveValue(null)
            return
        }

        val request = FileValidationRequest()
        activeFileValidation = request
        fileValidationExecutor.execute {
            if (activeFileValidation !== request) return@execute
            var errorResource: Int? = null
            for (uri in uris) {
                errorResource = imageValidationError(uri, request)
                if (errorResource != null) break
            }
            runOnUiThread {
                if (isDestroyed || activeFileValidation !== request || filePathCallback !== callback) {
                    return@runOnUiThread
                }
                activeFileValidation = null
                filePathCallback = null
                errorResource?.let { showMessage(getString(it)) }
                callback.onReceiveValue(if (errorResource == null) uris.toTypedArray() else null)
            }
        }
    }

    private fun imageValidationError(uri: Uri, request: FileValidationRequest): Int? {
        return try {
            var size = -1L
            var displayName = ""
            contentResolver.query(uri, null, null, null, null)?.use { cursor ->
                if (cursor.moveToFirst()) {
                    val sizeIndex = cursor.getColumnIndex(OpenableColumns.SIZE)
                    val nameIndex = cursor.getColumnIndex(OpenableColumns.DISPLAY_NAME)
                    if (sizeIndex >= 0 && !cursor.isNull(sizeIndex)) size = cursor.getLong(sizeIndex)
                    if (nameIndex >= 0) displayName = cursor.getString(nameIndex).orEmpty()
                }
            }
            val mime = contentResolver.getType(uri)?.lowercase()
            val extensionAllowed = displayName.substringAfterLast('.', "").lowercase() in ALLOWED_IMAGE_EXTENSIONS
            val typeAllowed = when {
                mime != null && mime in ALLOWED_IMAGE_MIME_TYPES -> true
                mime == null || mime == "application/octet-stream" -> extensionAllowed
                else -> false
            }
            if (!typeAllowed) return R.string.file_type_error
            if (size < 0L) {
                size = contentResolver.openAssetFileDescriptor(uri, "r")?.use { it.length } ?: -1L
            }
            val sizeAllowed = if (size >= 0L) {
                size > 0L && size <= MAX_IMAGE_BYTES
            } else {
                hasBoundedNonEmptyContent(uri, request)
            }
            if (sizeAllowed) null else R.string.file_size_error
        } catch (_: Exception) {
            R.string.file_type_error
        }
    }

    private fun hasBoundedNonEmptyContent(uri: Uri, request: FileValidationRequest): Boolean {
        val input = contentResolver.openInputStream(uri) ?: return false
        request.input = input
        if (activeFileValidation !== request) {
            input.close()
            if (request.input === input) request.input = null
            return false
        }
        var total = 0L
        val buffer = ByteArray(8192)
        try {
            input.use {
                while (true) {
                    val count = it.read(buffer)
                    if (count < 0) break
                    total += count
                    if (total > MAX_IMAGE_BYTES) return false
                }
            }
            return total > 0L
        } finally {
            if (request.input === input) request.input = null
        }
    }

    internal fun cancelFileChooser() {
        try {
            activeFileValidation?.input?.close()
        } catch (_: Exception) {
            // 取消时尽力关闭流，回调身份检查会忽略迟到结果。
        }
        activeFileValidation = null
        filePathCallback?.onReceiveValue(null)
        filePathCallback = null
    }

    private class FileValidationRequest {
        @Volatile
        var input: InputStream? = null
    }

    private fun configureSystemBars(root: View) {
        val lightBars = resources.getBoolean(R.bool.light_system_bars)
        if (Build.VERSION.SDK_INT >= 30) {
            window.setDecorFitsSystemWindows(false)
            val mask = android.view.WindowInsetsController.APPEARANCE_LIGHT_STATUS_BARS or
                android.view.WindowInsetsController.APPEARANCE_LIGHT_NAVIGATION_BARS
            val appearance = if (lightBars) mask else 0
            window.insetsController?.setSystemBarsAppearance(appearance, mask)
        } else {
            @Suppress("DEPRECATION")
            window.decorView.systemUiVisibility = (
                View.SYSTEM_UI_FLAG_LAYOUT_STABLE or
                    View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN or
                    View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION or
                    if (lightBars) View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR or View.SYSTEM_UI_FLAG_LIGHT_NAVIGATION_BAR else 0
                )
        }
        if (Build.VERSION.SDK_INT >= 29) {
            window.isNavigationBarContrastEnforced = false
        }
        root.setOnApplyWindowInsetsListener { view, insets ->
            if (Build.VERSION.SDK_INT >= 30) {
                val bars = insets.getInsets(WindowInsets.Type.systemBars())
                val ime = insets.getInsets(WindowInsets.Type.ime())
                view.setPadding(bars.left, bars.top, bars.right, max(bars.bottom, ime.bottom))
            } else {
                @Suppress("DEPRECATION")
                view.setPadding(
                    insets.systemWindowInsetLeft,
                    insets.systemWindowInsetTop,
                    insets.systemWindowInsetRight,
                    insets.systemWindowInsetBottom,
                )
            }
            insets
        }
        root.requestApplyInsets()
    }

    override fun onRequestPermissionsResult(requestCode: Int, permissions: Array<out String>, grantResults: IntArray) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        panelController?.onStoragePermissionResult(
            grantResults.isNotEmpty() && grantResults[0] == android.content.pm.PackageManager.PERMISSION_GRANTED,
        )
    }

    override fun onDestroy() {
        connectionForm?.close()
        cancelFileChooser()
        fileValidationExecutor.shutdownNow()
        panelController?.destroy(clearWebData = true)
        panelController = null
        super.onDestroy()
    }

    companion object {
        private const val FILE_CHOOSER_REQUEST = 4101
        private const val MAX_IMAGE_BYTES = 5L * 1024L * 1024L
        private val ALLOWED_IMAGE_MIME_TYPES = arrayOf(
            "image/png",
            "image/jpeg",
            "image/gif",
            "image/webp",
        )
        private val ALLOWED_IMAGE_EXTENSIONS = setOf("png", "jpg", "jpeg", "gif", "webp")
    }
}
