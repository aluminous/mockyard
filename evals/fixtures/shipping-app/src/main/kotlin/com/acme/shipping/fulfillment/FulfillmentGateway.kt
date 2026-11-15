package com.acme.shipping.fulfillment

import com.acme.shipping.config.FulfillmentConfig
import com.acme.shipping.fulfillment.generated.ShipmentsApi
import com.acme.shipping.fulfillment.generated.infrastructure.ApiClient
import com.acme.shipping.fulfillment.generated.infrastructure.ApiClient.ApiResponse
import com.acme.shipping.fulfillment.generated.model.AddressDto
import com.acme.shipping.fulfillment.generated.model.CreateShipmentRequest
import com.acme.shipping.fulfillment.generated.model.ErrorResponse
import com.acme.shipping.fulfillment.generated.model.ShipmentItemDto
import com.acme.shipping.fulfillment.generated.model.ShipmentResponse
import java.util.concurrent.TimeUnit
import okhttp3.OkHttpClient

class InvalidShipmentException(val fields: Map<String, String>) : RuntimeException("invalid shipment: $fields")
class ShipmentNotCancellableException(message: String) : RuntimeException(message)
class FulfillmentUnavailableException(status: Int, body: String?) : RuntimeException("fulfillment answered $status: $body")

/** The one place the shipping app talks to the fulfillment service. */
class FulfillmentGateway(private val api: ShipmentsApi) {

    companion object {
        fun create(config: FulfillmentConfig): FulfillmentGateway {
            val http = OkHttpClient.Builder()
                .addInterceptor(AuthInterceptor { config.token })
                .addInterceptor(RetryInterceptor(config.maxRetries))
                .callTimeout(config.timeoutMs, TimeUnit.MILLISECONDS)
                .build()
            return FulfillmentGateway(ShipmentsApi(config.baseUrl, http))
        }
    }

    fun requestShipment(orderId: String, lines: List<Pair<String, Int>>, address: AddressDto): ShipmentResponse {
        val request = CreateShipmentRequest(orderId, lines.map { (sku, qty) -> ShipmentItemDto(sku, qty) }, address)
        return when (val r = api.createShipmentWithHttpInfo(request)) {
            is ApiResponse.Success -> r.data
            is ApiResponse.ClientError -> {
                val error = parseError(r.body)
                if (r.statusCode == 400 && error?.code == "VALIDATION_FAILED") {
                    throw InvalidShipmentException(error.fields.orEmpty().associate { it.field to it.message })
                }
                throw FulfillmentUnavailableException(r.statusCode, r.body)
            }
            is ApiResponse.ServerError -> throw FulfillmentUnavailableException(r.statusCode, r.body)
        }
    }

    /** null when the service does not know the shipment (404 SHIPMENT_NOT_FOUND). */
    fun shipment(id: String): ShipmentResponse? = when (val r = api.getShipmentWithHttpInfo(id)) {
        is ApiResponse.Success -> r.data
        is ApiResponse.ClientError -> if (r.statusCode == 404) null else throw FulfillmentUnavailableException(r.statusCode, r.body)
        is ApiResponse.ServerError -> throw FulfillmentUnavailableException(r.statusCode, r.body)
    }

    fun shipmentsForOrder(orderId: String): List<ShipmentResponse> {
        val out = mutableListOf<ShipmentResponse>()
        var page = 0
        while (true) {
            val r = api.listShipmentsWithHttpInfo(orderId, page = page, size = 50)
            if (r !is ApiResponse.Success) throw FulfillmentUnavailableException(r.statusCode, null)
            out += r.data.content
            if (page + 1 >= r.data.page.totalPages) return out
            page++
        }
    }

    /**
     * Cancels a shipment. 409 INVALID_STATE means it already left the warehouse (or was cancelled
     * before): customer service then has to start a return instead.
     */
    fun cancel(id: String): ShipmentResponse = when (val r = api.cancelShipmentWithHttpInfo(id)) {
        is ApiResponse.Success -> r.data
        is ApiResponse.ClientError -> {
            val error = parseError(r.body)
            when {
                r.statusCode == 409 && error?.code == "INVALID_STATE" -> throw ShipmentNotCancellableException(error.message)
                r.statusCode == 404 -> throw NoSuchElementException("no shipment $id")
                else -> throw FulfillmentUnavailableException(r.statusCode, r.body)
            }
        }
        is ApiResponse.ServerError -> throw FulfillmentUnavailableException(r.statusCode, r.body)
    }

    private fun parseError(body: String?): ErrorResponse? =
        body?.let { runCatching { ApiClient.JSON.decodeFromString<ErrorResponse>(it) }.getOrNull() }
}
