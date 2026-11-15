package com.acme.shipping.config

data class FulfillmentConfig(
    val baseUrl: String,
    val token: String,
    val timeoutMs: Long = 3000,
    val maxRetries: Int = 2,
) {
    companion object {
        fun fromEnv(env: Map<String, String> = System.getenv()) = FulfillmentConfig(
            baseUrl = env["FULFILLMENT_BASE_URL"] ?: "http://fulfillment.internal:8080",
            token = env["FULFILLMENT_TOKEN"] ?: "",
        )
    }
}
