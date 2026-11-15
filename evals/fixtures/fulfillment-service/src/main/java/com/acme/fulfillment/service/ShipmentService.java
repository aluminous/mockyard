package com.acme.fulfillment.service;

import com.acme.fulfillment.domain.Shipment;
import com.acme.fulfillment.domain.ShipmentNotFoundException;
import java.time.Clock;
import java.time.Instant;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.atomic.AtomicLong;
import org.springframework.stereotype.Service;

@Service
public class ShipmentService {
    private final Map<String, Shipment> shipments = new ConcurrentHashMap<>();
    private final AtomicLong sequence = new AtomicLong(100_000);
    private final Clock clock;

    public ShipmentService(Clock clock) {
        this.clock = clock;
    }

    public Shipment create(String orderId, List<Shipment.Line> lines, Shipment.Destination destination) {
        String id = "shp-" + sequence.incrementAndGet();
        Shipment shipment = new Shipment(id, orderId, lines, destination, Instant.now(clock));
        shipments.put(id, shipment);
        return shipment;
    }

    public Shipment get(String id) {
        Shipment shipment = shipments.get(id);
        if (shipment == null) {
            throw new ShipmentNotFoundException(id);
        }
        return shipment;
    }

    public List<Shipment> forOrder(String orderId) {
        List<Shipment> result = new ArrayList<>();
        for (Shipment s : shipments.values()) {
            if (s.orderId().equals(orderId)) {
                result.add(s);
            }
        }
        result.sort((a, b) -> a.id().compareTo(b.id()));
        return result;
    }

    public Shipment cancel(String id) {
        Shipment shipment = get(id);
        shipment.cancel(Instant.now(clock));
        return shipment;
    }
}
