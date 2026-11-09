package com.bubblepost.pet

import android.text.Editable
import android.text.TextWatcher
import android.text.method.PasswordTransformationMethod
import android.view.View
import android.view.inputmethod.EditorInfo
import android.widget.Button
import android.widget.CheckBox
import android.widget.EditText
import android.widget.ProgressBar
import android.widget.RadioGroup
import android.widget.TextView
import java.util.concurrent.Executors

class ConnectionFormController(
    private val activity: MainActivity,
    view: View,
    initial: ConnectionConfig?,
    hasPanel: Boolean,
    remembered: Boolean,
    initialMessage: String?,
    private val onEnter: (ConnectionConfig, Boolean) -> Unit,
    private val onReturn: () -> Unit,
    private val onForget: () -> Unit,
) {
    private val heading = view.findViewById<TextView>(R.id.connection_heading)
    private val protocolGroup = view.findViewById<RadioGroup>(R.id.protocol_group)
    private val hostInput = view.findViewById<EditText>(R.id.host_input)
    private val portInput = view.findViewById<EditText>(R.id.port_input)
    private val tokenInput = view.findViewById<EditText>(R.id.token_input)
    private val httpWarning = view.findViewById<TextView>(R.id.http_warning)
    private val rememberInput = view.findViewById<CheckBox>(R.id.remember_connection)
    private val status = view.findViewById<TextView>(R.id.connection_status)
    private val progress = view.findViewById<ProgressBar>(R.id.test_progress)
    private val testButton = view.findViewById<Button>(R.id.test_button)
    private val enterButton = view.findViewById<Button>(R.id.enter_button)
    private val returnButton = view.findViewById<Button>(R.id.return_button)
    private val forgetButton = view.findViewById<Button>(R.id.forget_button)

    private val executor = Executors.newSingleThreadExecutor()
    private val tester = ConnectionTester()
    private var activeCall: ConnectionTestCall? = null
    private val baselineOrigin = initial?.origin
    private var testedConnection: ConnectionConfig? = null
    private var generation = 0
    private var testing = false
    private var updating = false
    private var closed = false

    init {
        heading.setText(if (hasPanel) R.string.connection_settings else R.string.connection_title)
        initial?.let { config ->
            if (config.scheme == "http") {
                protocolGroup.check(R.id.protocol_http)
            } else {
                protocolGroup.check(R.id.protocol_https)
            }
            hostInput.setText(config.host)
            portInput.setText(config.port.toString())
            tokenInput.setText(config.token)
            tokenInput.setSelection(tokenInput.text.length)
        }
        rememberInput.isChecked = remembered
        returnButton.visibility = if (hasPanel) View.VISIBLE else View.GONE
        forgetButton.visibility = if (hasPanel || remembered) View.VISIBLE else View.GONE
        updateProtocolWarning()

        protocolGroup.setOnCheckedChangeListener { _, _ ->
            updateProtocolWarning()
            onConnectionEdited(originMayHaveChanged = true)
        }
        hostInput.addTextChangedListener(EditorWatcher(originMayHaveChanged = true))
        portInput.addTextChangedListener(EditorWatcher(originMayHaveChanged = true))
        tokenInput.addTextChangedListener(EditorWatcher(originMayHaveChanged = false))

        view.findViewById<CheckBox>(R.id.show_token).setOnCheckedChangeListener { _, checked ->
            tokenInput.transformationMethod = if (checked) {
                null
            } else {
                PasswordTransformationMethod.getInstance()
            }
            tokenInput.setSelection(tokenInput.text.length)
        }
        tokenInput.setOnEditorActionListener { _, actionId, _ ->
            if (actionId == EditorInfo.IME_ACTION_DONE && testButton.isEnabled) {
                startTest()
                true
            } else {
                false
            }
        }
        testButton.setOnClickListener { startTest() }
        enterButton.setOnClickListener {
            testedConnection?.let { config -> onEnter(config, rememberInput.isChecked) }
        }
        returnButton.setOnClickListener { onReturn() }
        forgetButton.setOnClickListener { onForget() }
        if (initialMessage != null) showStatus(initialMessage, success = false)
    }

    fun close() {
        closed = true
        generation++
        activeCall?.cancel()
        activeCall = null
        executor.shutdownNow()
    }

    private fun updateProtocolWarning() {
        httpWarning.visibility = if (scheme() == "http") View.VISIBLE else View.GONE
    }

    private fun scheme(): String =
        if (protocolGroup.checkedRadioButtonId == R.id.protocol_http) "http" else "https"

    private fun currentOrigin(): String? = ConnectionConfig.parse(
        scheme(),
        hostInput.text.toString(),
        portInput.text.toString(),
        "validation-only",
    ).config?.origin

    private fun onConnectionEdited(originMayHaveChanged: Boolean) {
        if (updating) return
        if (originMayHaveChanged && currentOrigin() != baselineOrigin && tokenInput.text.isNotEmpty()) {
            updating = true
            tokenInput.text.clear()
            updating = false
        }
        testedConnection = null
        enterButton.isEnabled = false
        if (testing) {
            generation++
            activeCall?.cancel()
            activeCall = null
            testing = false
            progress.visibility = View.GONE
            testButton.isEnabled = true
        }
        status.visibility = View.GONE
    }

    private fun startTest() {
        val parsed = ConnectionConfig.parse(
            scheme(),
            hostInput.text.toString(),
            portInput.text.toString(),
            tokenInput.text.toString(),
        )
        val config = parsed.config
        if (config == null) {
            val message = when (parsed.error) {
                ConnectionInputError.HOST_REQUIRED -> R.string.host_required
                ConnectionInputError.HOST_INVALID -> R.string.host_invalid
                ConnectionInputError.PORT_INVALID -> R.string.port_invalid
                ConnectionInputError.TOKEN_REQUIRED -> R.string.token_required
                null -> R.string.network_error
            }
            showStatus(activity.getString(message), success = false)
            return
        }

        if (HttpProxyGuard.hasExplicitProxy(activity, config)) {
            showStatus(activity.getString(R.string.http_proxy_blocked), success = false)
            return
        }

        activeCall?.cancel()
        val call = tester.newCall()
        activeCall = call
        testedConnection = null
        testing = true
        val requestGeneration = ++generation
        testButton.isEnabled = false
        enterButton.isEnabled = false
        progress.visibility = View.VISIBLE
        showStatus(activity.getString(R.string.testing_connection), success = true)
        executor.execute {
            val result = call.test(config)
            activity.runOnUiThread {
                if (activeCall === call) activeCall = null
                if (closed || requestGeneration != generation || activity.isDestroyed) return@runOnUiThread
                testing = false
                progress.visibility = View.GONE
                testButton.isEnabled = true
                when (result) {
                    is ConnectionTestResult.Success -> {
                        testedConnection = result.config
                        enterButton.isEnabled = true
                        showStatus(activity.getString(R.string.connection_succeeded), success = true)
                    }
                    is ConnectionTestResult.Failure -> {
                        showStatus(failureMessage(result), success = false)
                    }
                }
            }
        }
    }

    private fun failureMessage(result: ConnectionTestResult.Failure): String {
        val resource = when (result.reason) {
            ConnectionFailure.TIMEOUT -> R.string.timeout_error
            ConnectionFailure.CERTIFICATE -> R.string.certificate_error
            ConnectionFailure.TOKEN -> R.string.token_error
            ConnectionFailure.INCOMPATIBLE_PANEL -> R.string.incompatible_panel
            ConnectionFailure.REDIRECT -> R.string.redirect_blocked
            ConnectionFailure.NETWORK -> R.string.network_error
            ConnectionFailure.HTTP_TARGET_UNSUPPORTED -> R.string.http_target_unsupported
            ConnectionFailure.HTTP_STATUS -> R.string.server_http_error
        }
        return if (result.reason == ConnectionFailure.HTTP_STATUS) {
            activity.getString(resource, result.statusCode ?: 0)
        } else {
            activity.getString(resource)
        }
    }

    private fun showStatus(message: String, success: Boolean) {
        status.text = message
        status.setTextColor(activity.getColor(if (success) R.color.accent else R.color.danger))
        status.visibility = View.VISIBLE
    }

    private inner class EditorWatcher(
        private val originMayHaveChanged: Boolean,
    ) : TextWatcher {
        override fun beforeTextChanged(s: CharSequence?, start: Int, count: Int, after: Int) = Unit
        override fun onTextChanged(s: CharSequence?, start: Int, before: Int, count: Int) = Unit
        override fun afterTextChanged(s: Editable?) = onConnectionEdited(originMayHaveChanged)
    }
}
