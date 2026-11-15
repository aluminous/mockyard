package com.acme.fulfillment.api.dto;

import com.acme.fulfillment.domain.Shipment;
import java.time.Instant;
import java.util.List;

/** Serialised with non_null inclusion: cancelledAt and carrier appear only once set. */
public record ShipmentResponse(
        String id,
        String orderId,
        String status,
        List<ShipmentItemDto> items,
        AddressDto address,
        String carrier,
        Instant createdAt,
        Instant cancelledAt) {

    public static ShipmentResponse from(Shipment s) {
        var d = s.destination();
        return new ShipmentResponse(
                s.id(),
                s.orderId(),
                s.status().name(),
                s.lines().stream().map(l -> new ShipmentItemDto(l.sku(), l.quantity())).toList(),
                new AddressDto(d.name(), d.street(), d.city(), d.postalCode(), d.country()),
                s.carrier(),
                s.createdAt(),
                s.cancelledAt());
    }
}
