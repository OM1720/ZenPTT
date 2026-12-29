// Reads the support policy from the same server as the diagnostic uploader.
package app.zenptt

import java.io.IOException
import java.util.concurrent.TimeUnit
import java.util.UUID
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.jsonObject
import okhttp3.Call
import okhttp3.Callback
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response

internal const val DIAGNOSTIC_POLICY_TIMEOUT_MS = 5_000L

internal data class DiagnosticPolicy(val enabled: Boolean, val collectionId: String?)

internal fun interface DiagnosticPolicyClient {
    fun read(address: String, completed: (DiagnosticPolicy?) -> Unit): () -> Unit
}

internal class OkHttpDiagnosticPolicyClient : DiagnosticPolicyClient {
    private val client = OkHttpClient.Builder()
        .callTimeout(DIAGNOSTIC_POLICY_TIMEOUT_MS, TimeUnit.MILLISECONDS)
        .followRedirects(false).followSslRedirects(false).retryOnConnectionFailure(false).build()

    override fun read(address: String, completed: (DiagnosticPolicy?) -> Unit): () -> Unit {
        val request = runCatching {
            Request.Builder().url(serverHttpUrl(address, "/diagnostics/policy"))
                .header("Cache-Control", "no-store").build()
        }.getOrElse {
            completed(null)
            return {}
        }
        val call = client.newCall(request)
        call.enqueue(object : Callback {
            override fun onFailure(call: Call, e: IOException) = completed(null)

            override fun onResponse(call: Call, response: Response) {
                val enabled = response.use {
                    if (!it.isSuccessful) return@use null
                    runCatching {
                        val source = it.body?.source() ?: return@runCatching null
                        if (source.request(1025)) return@runCatching null
                        val payload = Json.parseToJsonElement(source.readUtf8()).jsonObject
                        val value = payload["enabled"] as? JsonPrimitive
                        val active = value?.takeUnless { it.isString }?.booleanOrNull ?: return@runCatching null
                        val id = (payload["collectionId"] as? JsonPrimitive)?.takeIf { it.isString }?.content
                        if (active && payload.containsKey("collectionId") && (id == null || UUID.fromString(id).let {
                            it.version() != 4 || it.toString() != id
                        })) return@runCatching null
                        DiagnosticPolicy(active, id)
                    }.getOrNull()
                }
                completed(enabled)
            }
        })
        return { call.cancel() }
    }
}
