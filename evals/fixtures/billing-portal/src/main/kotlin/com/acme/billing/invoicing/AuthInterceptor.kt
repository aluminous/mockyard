package com.acme.billing.invoicing

import okhttp3.Interceptor
import okhttp3.Response
import java.util.UUID

/** Every call to the invoicing API carries the portal's bearer token and a correlation id. */
class AuthInterceptor(private val token: String) : Interceptor {
    override fun intercept(chain: Interceptor.Chain): Response {
        val request = chain.request().newBuilder()
            .header("Authorization", "Bearer $token")
            .header("Accept", "application/json, application/problem+json")
            .header("X-Correlation-Id", UUID.randomUUID().toString())
            .build()
        return chain.proceed(request)
    }
}
