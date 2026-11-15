package com.acme.fulfillment.api;

import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.header;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.autoconfigure.web.servlet.AutoConfigureMockMvc;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.http.MediaType;
import org.springframework.test.web.servlet.MockMvc;

@SpringBootTest
@AutoConfigureMockMvc
class ShipmentControllerTest {
    private static final String BODY = """
            {"orderId": "ord-1",
             "items": [{"sku": "KIT-1001", "quantity": 2}],
             "address": {"name": "A. Jansen", "street": "Damrak 1", "city": "Amsterdam",
                         "postalCode": "1012 LG", "country": "NL"}}
            """;

    @Autowired MockMvc mvc;

    @Test
    void createThenGet() throws Exception {
        mvc.perform(post("/api/v1/shipments").header("Authorization", "Bearer t")
                        .contentType(MediaType.APPLICATION_JSON).content(BODY))
                .andExpect(status().isCreated())
                .andExpect(header().string("Location", "/api/v1/shipments/shp-100001"))
                .andExpect(jsonPath("$.id").value("shp-100001"))
                .andExpect(jsonPath("$.status").value("CREATED"))
                .andExpect(jsonPath("$.items[0].quantity").value(2))
                .andExpect(jsonPath("$.cancelledAt").doesNotExist())
                .andExpect(jsonPath("$.carrier").doesNotExist());
        mvc.perform(get("/api/v1/shipments/shp-100001").header("Authorization", "Bearer t"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.orderId").value("ord-1"));
    }

    @Test
    void cancelTwiceIsAConflict() throws Exception {
        String id = "shp-100001";
        mvc.perform(post("/api/v1/shipments").header("Authorization", "Bearer t")
                .contentType(MediaType.APPLICATION_JSON).content(BODY));
        mvc.perform(post("/api/v1/shipments/" + id + "/cancel").header("Authorization", "Bearer t"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.status").value("CANCELLED"))
                .andExpect(jsonPath("$.cancelledAt").exists());
        mvc.perform(post("/api/v1/shipments/" + id + "/cancel").header("Authorization", "Bearer t"))
                .andExpect(status().isConflict())
                .andExpect(jsonPath("$.code").value("INVALID_STATE"))
                .andExpect(jsonPath("$.fields").doesNotExist());
    }

    @Test
    void unknownShipment() throws Exception {
        mvc.perform(get("/api/v1/shipments/shp-1").header("Authorization", "Bearer t"))
                .andExpect(status().isNotFound())
                .andExpect(jsonPath("$.code").value("SHIPMENT_NOT_FOUND"))
                .andExpect(jsonPath("$.message").value("Shipment shp-1 not found"));
    }

    @Test
    void emptyItemsIsAValidationError() throws Exception {
        mvc.perform(post("/api/v1/shipments").header("Authorization", "Bearer t")
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(BODY.replace("[{\"sku\": \"KIT-1001\", \"quantity\": 2}]", "[]")))
                .andExpect(status().isBadRequest())
                .andExpect(jsonPath("$.code").value("VALIDATION_FAILED"))
                .andExpect(jsonPath("$.fields[0].field").value("items"))
                .andExpect(jsonPath("$.fields[0].message").value("must not be empty"));
    }

    @Test
    void listByOrder() throws Exception {
        mvc.perform(get("/api/v1/shipments").param("orderId", "ord-none").header("Authorization", "Bearer t"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.content").isEmpty())
                .andExpect(jsonPath("$.page.totalElements").value(0));
    }
}
