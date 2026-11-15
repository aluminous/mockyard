package com.acme.shipping

import com.acme.shipping.checkout.PaidOrder
import com.acme.shipping.checkout.ShipmentService
import com.acme.shipping.config.FulfillmentConfig
import com.acme.shipping.fulfillment.FulfillmentGateway
import com.acme.shipping.fulfillment.generated.model.AddressDto

/** Smoke run against a fulfillment instance: create, read, list, cancel twice. */
fun main() {
    val service = ShipmentService(FulfillmentGateway.create(FulfillmentConfig.fromEnv()))
    val order = PaidOrder(
        id = "ord-5001",
        lines = listOf("KIT-1001" to 2, "GAR-2003" to 1),
        address = AddressDto("A. Jansen", "Damrak 1", "Amsterdam", "1012 LG", "NL"),
    )
    val shipment = service.onOrderPaid(order)
    println("created ${shipment.id}: ${service.statusLine(shipment.id)}")
    println("order has ${service.shipmentsOf(order.id).size} shipment(s)")
    println("cancel: ${service.cancel(shipment.id)}")
    println("cancel again: ${service.cancel(shipment.id)}")
    println("unknown: ${service.statusLine("shp-0")}")
}
