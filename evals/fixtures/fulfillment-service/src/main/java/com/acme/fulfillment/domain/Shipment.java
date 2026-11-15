package com.acme.fulfillment.domain;

import java.time.Instant;
import java.util.List;

public class Shipment {
    private final String id;
    private final String orderId;
    private final List<Line> lines;
    private final Destination destination;
    private final Instant createdAt;
    private ShipmentStatus status = ShipmentStatus.CREATED;
    private Instant cancelledAt;
    private String carrier;

    public record Line(String sku, int quantity) {}

    public record Destination(String name, String street, String city, String postalCode, String country) {}

    public Shipment(String id, String orderId, List<Line> lines, Destination destination, Instant createdAt) {
        this.id = id;
        this.orderId = orderId;
        this.lines = List.copyOf(lines);
        this.destination = destination;
        this.createdAt = createdAt;
    }

    /** Only a shipment that has not left the warehouse can be cancelled. */
    public void cancel(Instant now) {
        if (status != ShipmentStatus.CREATED) {
            throw new InvalidShipmentStateException(id, status, "cancel");
        }
        status = ShipmentStatus.CANCELLED;
        cancelledAt = now;
    }

    public void dispatch(String carrier) {
        if (status != ShipmentStatus.CREATED) {
            throw new InvalidShipmentStateException(id, status, "dispatch");
        }
        this.status = ShipmentStatus.DISPATCHED;
        this.carrier = carrier;
    }

    public String id() { return id; }
    public String orderId() { return orderId; }
    public List<Line> lines() { return lines; }
    public Destination destination() { return destination; }
    public Instant createdAt() { return createdAt; }
    public ShipmentStatus status() { return status; }
    public Instant cancelledAt() { return cancelledAt; }
    public String carrier() { return carrier; }
}
