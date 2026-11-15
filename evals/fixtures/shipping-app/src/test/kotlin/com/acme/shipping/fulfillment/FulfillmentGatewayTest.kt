package com.acme.shipping.fulfillment

import com.acme.shipping.config.FulfillmentConfig
import com.acme.shipping.fulfillment.generated.model.AddressDto
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertNull
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer

class FulfillmentGatewayTest {
    private val address = AddressDto("A", "S 1", "C", "1000", "NL")

    private fun gateway(server: MockWebServer) =
        FulfillmentGateway.create(FulfillmentConfig(server.url("/").toString(), token = "test"))

    @Test
    fun `unknown shipment is null`() = MockWebServer().use { server ->
        server.enqueue(MockResponse().setResponseCode(404)
            .setBody("""{"code":"SHIPMENT_NOT_FOUND","message":"Shipment shp-1 not found"}"""))
        assertNull(gateway(server).shipment("shp-1"))
        assertEquals("Bearer test", server.takeRequest().getHeader("Authorization"))
    }

    @Test
    fun `cancel after dispatch is not cancellable`() = MockWebServer().use { server ->
        server.enqueue(MockResponse().setResponseCode(409)
            .setBody("""{"code":"INVALID_STATE","message":"Shipment shp-100001 is DISPATCHED and cannot cancel"}"""))
        assertFailsWith<ShipmentNotCancellableException> { gateway(server).cancel("shp-100001") }
        assertEquals("/api/v1/shipments/shp-100001/cancel", server.takeRequest().path)
    }

    @Test
    fun `validation errors carry the fields`() = MockWebServer().use { server ->
        server.enqueue(MockResponse().setResponseCode(400).setBody(
            """{"code":"VALIDATION_FAILED","message":"Request validation failed","fields":[{"field":"items","message":"must not be empty"}]}"""))
        val e = assertFailsWith<InvalidShipmentException> { gateway(server).requestShipment("o", emptyList(), address) }
        assertEquals(mapOf("items" to "must not be empty"), e.fields)
    }
}
