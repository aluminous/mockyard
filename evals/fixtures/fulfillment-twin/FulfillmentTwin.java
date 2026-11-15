// Runnable twin of fixtures/fulfillment-service (Spring Boot), JDK only:
//
//     java FulfillmentTwin.java --port 18481
//
// There is no Gradle/Maven/Spring on the machine that builds these evals, so the Spring source
// cannot run. This file re-implements it line by line with com.sun.net.httpserver so that the
// golden responses the graders compare against come from code that ran. Each block below names
// the Spring source it mirrors; Jackson's behaviour that matters is reproduced explicitly:
// record components serialised in declaration order, `default-property-inclusion: non_null`
// (null fields omitted), Instants as ISO-8601 strings (write-dates-as-timestamps: false).
// Approximations (marked APPROX): Spring's default error body for unmapped routes and missing
// request parameters, and Bean Validation messages for constraints the caller never violates.

import com.sun.net.httpserver.HttpExchange;
import com.sun.net.httpserver.HttpServer;
import java.io.IOException;
import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.net.URLDecoder;
import java.nio.charset.StandardCharsets;
import java.time.Instant;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.atomic.AtomicLong;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

public class FulfillmentTwin {

    // ---- domain (domain/Shipment.java, ShipmentStatus.java) --------------------------------
    enum Status { CREATED, DISPATCHED, DELIVERED, CANCELLED }

    record Line(String sku, int quantity) {}

    record Destination(String name, String street, String city, String postalCode, String country) {}

    static final class Shipment {
        final String id; final String orderId; final List<Line> lines; final Destination destination;
        final Instant createdAt; Status status = Status.CREATED; Instant cancelledAt; String carrier;

        Shipment(String id, String orderId, List<Line> lines, Destination d, Instant createdAt) {
            this.id = id; this.orderId = orderId; this.lines = List.copyOf(lines);
            this.destination = d; this.createdAt = createdAt;
        }

        void cancel(Instant now) {
            if (status != Status.CREATED) {
                throw new ApiError(409, "INVALID_STATE",
                        "Shipment " + id + " is " + status + " and cannot cancel");
            }
            status = Status.CANCELLED;
            cancelledAt = now;
        }
    }

    // ---- service (service/ShipmentService.java) ---------------------------------------------
    static final Map<String, Shipment> SHIPMENTS = new ConcurrentHashMap<>();
    static final AtomicLong SEQUENCE = new AtomicLong(100_000);

    static Shipment get(String id) {
        Shipment s = SHIPMENTS.get(id);
        if (s == null) throw new ApiError(404, "SHIPMENT_NOT_FOUND", "Shipment " + id + " not found");
        return s;
    }

    // ---- errors (api/ApiExceptionHandler.java, api/dto/ErrorResponse.java) -----------------
    static final class ApiError extends RuntimeException {
        final int status; final Object body;

        ApiError(int status, String code, String message) {
            this(status, error(code, message, null));
        }

        ApiError(int status, Object body) {
            super(String.valueOf(body));
            this.status = status; this.body = body;
        }
    }

    static Map<String, Object> error(String code, String message, List<Object> fields) {
        Map<String, Object> m = obj("code", code, "message", message);
        if (fields != null) m.put("fields", fields);
        return m;
    }

    // ---- response DTOs (api/dto/ShipmentResponse.java, PageResponse.java) --------------------
    static Map<String, Object> response(Shipment s) {
        List<Object> items = new ArrayList<>();
        for (Line l : s.lines) items.add(obj("sku", l.sku(), "quantity", l.quantity()));
        Destination d = s.destination;
        return obj("id", s.id, "orderId", s.orderId, "status", s.status.name(), "items", items,
                "address", obj("name", d.name(), "street", d.street(), "city", d.city(),
                        "postalCode", d.postalCode(), "country", d.country()),
                "carrier", s.carrier, "createdAt", s.createdAt.toString(),
                "cancelledAt", s.cancelledAt == null ? null : s.cancelledAt.toString());
    }

    static Map<String, Object> page(List<Object> all, int number, int size) {
        int from = Math.min(number * size, all.size());
        int to = Math.min(from + size, all.size());
        int pages = all.isEmpty() ? 0 : (all.size() + size - 1) / size;
        return obj("content", new ArrayList<>(all.subList(from, to)),
                "page", obj("number", number, "size", size, "totalElements", (long) all.size(), "totalPages", pages));
    }

    // ---- validation (api/dto/CreateShipmentRequest.java, ShipmentItemDto.java, AddressDto.java)
    @SuppressWarnings("unchecked")
    static List<Object> validate(Map<String, Object> req) {
        List<String[]> errs = new ArrayList<>();
        blank(errs, "orderId", req.get("orderId"));
        Object items = req.get("items");
        if (!(items instanceof List<?> list) || list.isEmpty()) {
            errs.add(new String[] {"items", "must not be empty"});
        } else {
            for (int i = 0; i < list.size(); i++) {
                Map<String, Object> it = (Map<String, Object>) list.get(i);
                blank(errs, "items[" + i + "].sku", it.get("sku"));
                Object q = it.get("quantity");
                long qty = q instanceof Number n ? n.longValue() : 0;  // int field: absent -> 0
                if (qty < 1) errs.add(new String[] {"items[" + i + "].quantity", "must be greater than or equal to 1"});
            }
        }
        Object address = req.get("address");
        if (!(address instanceof Map<?, ?>)) {
            errs.add(new String[] {"address", "must not be null"});
        } else {
            Map<String, Object> a = (Map<String, Object>) address;
            for (String f : List.of("name", "street", "city", "postalCode", "country")) blank(errs, "address." + f, a.get(f));
            Object c = a.get("country");
            if (c instanceof String s && !s.isBlank() && s.length() != 2) {
                errs.add(new String[] {"address.country", "size must be between 2 and 2"});
            }
        }
        errs.sort(Comparator.comparing(e -> e[0]));
        List<Object> out = new ArrayList<>();
        for (String[] e : errs) out.add(obj("field", e[0], "message", e[1]));
        return out;
    }

    static void blank(List<String[]> errs, String field, Object v) {
        if (!(v instanceof String s) || s.isBlank()) errs.add(new String[] {field, "must not be blank"});
    }

    // ---- controller (api/ShipmentController.java) and filter (security/BearerTokenFilter.java)
    static final Pattern ONE = Pattern.compile("^/api/v1/shipments/([^/]+)$");
    static final Pattern CANCEL = Pattern.compile("^/api/v1/shipments/([^/]+)/cancel$");

    record Reply(int status, Object body, Map<String, String> headers) {
        Reply(int status, Object body) { this(status, body, Map.of()); }
    }

    @SuppressWarnings("unchecked")
    static Reply route(String method, String path, Map<String, String> query, String auth, String body) {
        if (path.equals("/actuator/health") && method.equals("GET")) return new Reply(200, obj("status", "UP"));
        if (path.startsWith("/api/") && (auth == null || !auth.startsWith("Bearer "))) {
            return new Reply(401, obj("code", "UNAUTHORIZED", "message", "Bearer token required"));
        }
        try {
            if (path.equals("/api/v1/shipments") && method.equals("POST")) {
                Object parsed;
                try {
                    parsed = new Json(body).parse();
                } catch (RuntimeException e) {
                    return new Reply(400, error("MALFORMED_REQUEST", "Request body is not valid JSON", null));
                }
                if (!(parsed instanceof Map<?, ?>)) {
                    return new Reply(400, error("MALFORMED_REQUEST", "Request body is not valid JSON", null));
                }
                Map<String, Object> req = (Map<String, Object>) parsed;
                List<Object> fields = validate(req);
                if (!fields.isEmpty()) return new Reply(400, error("VALIDATION_FAILED", "Request validation failed", fields));
                List<Line> lines = new ArrayList<>();
                for (Object o : (List<Object>) req.get("items")) {
                    Map<String, Object> it = (Map<String, Object>) o;
                    lines.add(new Line((String) it.get("sku"), ((Number) it.get("quantity")).intValue()));
                }
                Map<String, Object> a = (Map<String, Object>) req.get("address");
                Destination d = new Destination((String) a.get("name"), (String) a.get("street"),
                        (String) a.get("city"), (String) a.get("postalCode"), (String) a.get("country"));
                String id = "shp-" + SEQUENCE.incrementAndGet();
                Shipment s = new Shipment(id, (String) req.get("orderId"), lines, d, Instant.now());
                SHIPMENTS.put(id, s);
                return new Reply(201, response(s), Map.of("Location", "/api/v1/shipments/" + id));
            }
            if (path.equals("/api/v1/shipments") && method.equals("GET")) {
                String orderId = query.get("orderId");
                if (orderId == null) return new Reply(400, springError(400, "Bad Request", path)); // APPROX
                int number = Integer.parseInt(query.getOrDefault("page", "0"));
                int size = Integer.parseInt(query.getOrDefault("size", "20"));
                List<Shipment> found = new ArrayList<>();
                for (Shipment s : SHIPMENTS.values()) if (s.orderId.equals(orderId)) found.add(s);
                found.sort(Comparator.comparing(s -> s.id));
                List<Object> all = new ArrayList<>();
                for (Shipment s : found) all.add(response(s));
                return new Reply(200, page(all, number, size));
            }
            Matcher m = CANCEL.matcher(path);
            if (m.matches() && method.equals("POST")) {
                Shipment s = get(m.group(1));
                s.cancel(Instant.now());
                return new Reply(200, response(s));
            }
            m = ONE.matcher(path);
            if (m.matches() && method.equals("GET")) return new Reply(200, response(get(m.group(1))));
            return new Reply(404, springError(404, "Not Found", path)); // APPROX
        } catch (ApiError e) {
            return new Reply(e.status, e.body);
        }
    }

    static Map<String, Object> springError(int status, String error, String path) {
        return obj("timestamp", Instant.now().toString(), "status", status, "error", error, "path", path);
    }

    // ---- HTTP plumbing ----------------------------------------------------------------------
    public static void main(String[] args) throws IOException {
        int port = 18481;
        for (int i = 0; i < args.length - 1; i++) if (args[i].equals("--port")) port = Integer.parseInt(args[i + 1]);
        HttpServer server = HttpServer.create(new InetSocketAddress("127.0.0.1", port), 0);
        server.createContext("/", FulfillmentTwin::serve);
        server.start();
        System.out.println("fulfillment twin listening on http://127.0.0.1:" + port);
    }

    static void serve(HttpExchange ex) throws IOException {
        String body = new String(ex.getRequestBody().readAllBytes(), StandardCharsets.UTF_8);
        Map<String, String> query = new LinkedHashMap<>();
        String raw = ex.getRequestURI().getRawQuery();
        if (raw != null) {
            for (String pair : raw.split("&")) {
                int eq = pair.indexOf('=');
                if (eq > 0) query.put(URLDecoder.decode(pair.substring(0, eq), StandardCharsets.UTF_8),
                        URLDecoder.decode(pair.substring(eq + 1), StandardCharsets.UTF_8));
            }
        }
        Reply r = route(ex.getRequestMethod(), ex.getRequestURI().getPath(), query,
                ex.getRequestHeaders().getFirst("Authorization"), body);
        byte[] out = toJson(r.body()).getBytes(StandardCharsets.UTF_8);
        ex.getResponseHeaders().set("Content-Type", "application/json");
        r.headers().forEach((k, v) -> ex.getResponseHeaders().set(k, v));
        ex.sendResponseHeaders(r.status(), out.length);
        try (OutputStream os = ex.getResponseBody()) {
            os.write(out);
        }
    }

    // ---- minimal JSON ------------------------------------------------------------------------
    static Map<String, Object> obj(Object... kv) {
        Map<String, Object> m = new LinkedHashMap<>();
        for (int i = 0; i < kv.length; i += 2) if (kv[i + 1] != null) m.put((String) kv[i], kv[i + 1]); // non_null
        return m;
    }

    static String toJson(Object v) {
        if (v == null) return "null";
        if (v instanceof String s) {
            StringBuilder b = new StringBuilder("\"");
            for (char c : s.toCharArray()) {
                switch (c) {
                    case '"' -> b.append("\\\"");
                    case '\\' -> b.append("\\\\");
                    case '\n' -> b.append("\\n");
                    default -> { if (c < 0x20) b.append(String.format("\\u%04x", (int) c)); else b.append(c); }
                }
            }
            return b.append('"').toString();
        }
        if (v instanceof Number || v instanceof Boolean) return v.toString();
        if (v instanceof Map<?, ?> m) {
            List<String> parts = new ArrayList<>();
            m.forEach((k, val) -> parts.add(toJson(k) + ":" + toJson(val)));
            return "{" + String.join(",", parts) + "}";
        }
        if (v instanceof List<?> l) {
            List<String> parts = new ArrayList<>();
            for (Object o : l) parts.add(toJson(o));
            return "[" + String.join(",", parts) + "]";
        }
        throw new IllegalArgumentException("not JSON: " + v);
    }

    static final class Json {
        final String s; int i;

        Json(String s) { this.s = s == null ? "" : s; }

        Object parse() {
            Object v = value();
            ws();
            if (i != s.length()) throw new IllegalStateException("trailing data at " + i);
            return v;
        }

        void ws() { while (i < s.length() && Character.isWhitespace(s.charAt(i))) i++; }

        Object value() {
            ws();
            if (i >= s.length()) throw new IllegalStateException("unexpected end");
            char c = s.charAt(i);
            if (c == '{') {
                i++;
                Map<String, Object> m = new LinkedHashMap<>();
                ws();
                if (s.charAt(i) == '}') { i++; return m; }
                while (true) {
                    ws();
                    String k = string();
                    ws(); expect(':');
                    m.put(k, value());
                    ws();
                    if (s.charAt(i) == ',') { i++; continue; }
                    expect('}');
                    return m;
                }
            }
            if (c == '[') {
                i++;
                List<Object> l = new ArrayList<>();
                ws();
                if (s.charAt(i) == ']') { i++; return l; }
                while (true) {
                    l.add(value());
                    ws();
                    if (s.charAt(i) == ',') { i++; continue; }
                    expect(']');
                    return l;
                }
            }
            if (c == '"') return string();
            if (s.startsWith("true", i)) { i += 4; return Boolean.TRUE; }
            if (s.startsWith("false", i)) { i += 5; return Boolean.FALSE; }
            if (s.startsWith("null", i)) { i += 4; return null; }
            int start = i;
            while (i < s.length() && "+-0123456789.eE".indexOf(s.charAt(i)) >= 0) i++;
            String num = s.substring(start, i);
            if (num.isEmpty()) throw new IllegalStateException("bad value at " + start);
            return num.contains(".") || num.contains("e") || num.contains("E") ? (Object) Double.parseDouble(num) : (Object) Long.parseLong(num);
        }

        String string() {
            expect('"');
            StringBuilder b = new StringBuilder();
            while (s.charAt(i) != '"') {
                char c = s.charAt(i++);
                if (c == '\\') {
                    char e = s.charAt(i++);
                    switch (e) {
                        case 'n' -> b.append('\n');
                        case 't' -> b.append('\t');
                        case 'u' -> { b.append((char) Integer.parseInt(s.substring(i, i + 4), 16)); i += 4; }
                        default -> b.append(e);
                    }
                } else {
                    b.append(c);
                }
            }
            i++;
            return b.toString();
        }

        void expect(char c) {
            if (i >= s.length() || s.charAt(i) != c) throw new IllegalStateException("expected " + c + " at " + i);
            i++;
        }
    }
}
