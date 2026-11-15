package com.acme.billing.config

data class InvoicingConfig(
    val baseUrl: String = System.getenv("INVOICING_BASE_URL") ?: "http://invoicing.acme.test",
    val token: String = System.getenv("INVOICING_TOKEN") ?: "",
    val pageSize: Int = 25,
)
