package com.acme.shipping.fulfillment

import java.util.UUID
import okhttp3.Interceptor
import okhttp3.Response

/** Adds the service token and a request id to every fulfillment call. */
class AuthInterceptor(private val tokenProvider: () -> String) : Interceptor {
    override fun intercept(chain: Interceptor.Chain): Response {
        val request = chain.request().newBuilder()
            .header("Authorization", "Bearer ${tokenProvider()}")
            .header("X-Request-Id", UUID.randomUUID().toString())
            .header("Accept", "application/json")
            .build()
        return chain.proceed(request)
    }
}
