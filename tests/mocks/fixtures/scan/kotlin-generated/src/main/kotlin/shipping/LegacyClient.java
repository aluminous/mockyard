package shipping;

import okhttp3.OkHttpClient;
import okhttp3.Request;

// A Java client using a same-file constant with concatenation.
class LegacyClient {
    private static final String BASE = "/api/v0";

    Request labels(String id) {
        return new Request.Builder().url(BASE + "/labels/" + id).get().build();
    }
}
