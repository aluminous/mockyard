package com.acme.shipping.fulfillment

import okhttp3.Interceptor
import okhttp3.Response

/** Retries idempotent calls (GET) on 502/503/504 with a short backoff. */
class RetryInterceptor(private val maxRetries: Int, private val backoffMs: Long = 200) : Interceptor {
    override fun intercept(chain: Interceptor.Chain): Response {
        val request = chain.request()
        var response = chain.proceed(request)
        var attempt = 0
        while (request.method == "GET" && response.code in setOf(502, 503, 504) && attempt < maxRetries) {
            response.close()
            Thread.sleep(backoffMs * (1L shl attempt))
            attempt++
            response = chain.proceed(request)
        }
        return response
    }
}
