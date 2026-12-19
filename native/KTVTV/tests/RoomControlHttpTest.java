package local.friday.ktv;

import com.sun.net.httpserver.HttpServer;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.util.UUID;
import java.util.concurrent.atomic.AtomicInteger;
import org.json.JSONObject;

/** 用回环 HTTP 验证旧版兼容、游标续读、电视身份和 NAS 回退。 */
public final class RoomControlHttpTest {
    public static void main(String[] args)throws Exception {
        Path cache=Files.createTempDirectory(Paths.get(args[0]),"room-control-");
        HttpServer nas=HttpServer.create(new InetSocketAddress("127.0.0.1",0),0);
        String id=UUID.randomUUID().toString(), key="offline-test-000000000000000000000000000";
        String[] expected={"","?after=0","?after=36","?after=0",""};
        AtomicInteger calls=new AtomicInteger();
        try {
            nas.createContext("/v1/party",request->{
                try {
                    int n=calls.getAndIncrement();
                    if(!"GET".equals(request.getRequestMethod())||n>=expected.length||
                       !("/v1/party"+expected[n]).equals(request.getRequestURI().toString())||
                       n>0&&(!id.equals(request.getRequestHeaders().getFirst("X-KTV-TV-Instance"))||
                             !key.equals(request.getRequestHeaders().getFirst("X-KTV-TV-Key"))||
                             request.getRequestHeaders().containsKey("X-KTV-Key"))){
                        request.sendResponseHeaders(400,-1);
                        return;
                    }
                    JSONObject result=new JSONObject().put("active",true);
                    if(n==1)result.put("watch_cursor",Long.valueOf(36));
                    if(n==2)result=new JSONObject().put("code","tv_instance_changed");
                    byte[] data=result.toString().getBytes(StandardCharsets.UTF_8);
                    request.sendResponseHeaders(n==2?409:200,data.length);
                    request.getResponseBody().write(data);
                } catch(org.json.JSONException e){throw new AssertionError(e);} finally {request.close();}
            });
            nas.start();
            KtvClient tv=new KtvClient("http://127.0.0.1:"+nas.getAddress().getPort(),
                key,cache.toFile(),new KtvServerClock(()->10000L,System::currentTimeMillis));
            tv.instance(id);
            tv.roomControl(0);
            tv.observeStatus(new JSONObject().put("coordinator",true).put("party_watch",true));
            long cursor=tv.roomControl(-1).optLong("watch_cursor",0);
            if(cursor!=36)throw new AssertionError("cursor");
            try {
                tv.roomControl(cursor);
                throw new AssertionError("stale owner accepted");
            }catch(KtvClient.HttpFailure e){if(!e.televisionChanged())throw e;}
            tv.roomControl(0);
            tv.roomControl(36);
            if(calls.get()!=expected.length)throw new AssertionError("unexpected request count");
            System.out.println("RoomControlHttpTest passed");
        } finally {nas.stop(0);Files.delete(cache);}
    }
}
