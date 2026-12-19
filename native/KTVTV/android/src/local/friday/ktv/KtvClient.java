package local.friday.ktv;

import android.os.SystemClock;
import org.json.JSONObject;
import org.json.JSONArray;
import java.io.*;
import java.net.*;
import java.security.MessageDigest;
import java.util.*;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.function.BooleanSupplier;

/** Native LAN client. Authentication never appears in URLs, logs or exported diagnostics. */
public final class KtvClient {
    public final String origin;
    private final KtvEndpoint endpoint;
    private final String key;
    private final KtvServerClock serverClock;
    private volatile boolean coordinator,negotiated;
    private volatile boolean compactNegotiated,partyWatch;
    private String instance="";
    private final File cache;
    public final MediaCache mediaCache;
    private static final long LIMIT=345600044L;
    private static final String PLAYBACK_START="/v1/tv/playback-start";
    static final String PLAYBACK_REPORT="/v1/tv/playback";
    static final class HttpFailure extends IOException {
        final int status;
        HttpFailure(int status){this(status,status==401?"unauthorized":"request_failed");}
        HttpFailure(int status,String code){super(code);this.status=status;}
        boolean televisionChanged(){return status==409&&"tv_instance_changed".equals(getMessage());}
    }
    public KtvClient(String origin, String key, File cache) throws Exception {
        this(origin,key,cache,new KtvServerClock(SystemClock::elapsedRealtime,System::currentTimeMillis));
    }
    KtvClient(String origin,String key,File cache,KtvServerClock serverClock)throws Exception {
        endpoint=KtvEndpoint.parse(origin);
        if(key==null||!key.matches("[A-Za-z0-9_-]{32,128}"))throw new IOException("invalid_connection");
        this.origin=endpoint.base;this.key=key;this.cache=cache;this.serverClock=serverClock;
        if (!cache.exists() && !cache.mkdirs()) throw new IOException("cache_unavailable");
        mediaCache=new MediaCache(cache);
    }
    long serverSeconds(){return serverClock.epochSeconds();}
    boolean playbackCommandFresh(long created){
        long age=serverSeconds()-created;
        return age>=0&&age<20;
    }
    public boolean coordinator(){return coordinator;}
    public boolean negotiated(){return negotiated;}
    public void instance(String value)throws IOException{if(value==null||!value.matches("[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}"))throw new IOException("invalid_instance");instance=value;}
    boolean sameTelevisionEndpoint(KtvClient other){
        return other!=null&&!instance.isEmpty()&&instance.equals(other.instance)&&origin.equals(other.origin);
    }
    public void observeStatus(JSONObject value){
        coordinator=value.optBoolean("coordinator");
        partyWatch=coordinator&&Boolean.TRUE.equals(value.opt("party_watch"));
        JSONArray formats=value.optJSONArray("audio_formats");
        compactNegotiated=false;
        if(formats!=null)for(int i=0;i<formats.length();i++)if("aac_lc_m4a".equals(formats.optString(i)))compactNegotiated=true;
        negotiated=true;
    }
    JSONObject roomControl(long after)throws Exception{
        if(!partyWatch)return controlJson("/v1/party",null);
        JSONObject room=controlJson("/v1/party?after="+Math.max(0,after),null);
        // NAS 在演唱中回退到旧版时，继续使用旧的即时读取协议。
        if(room.opt("watch_cursor")==null)partyWatch=false;
        return room;
    }
    public boolean compactNegotiated(){return compactNegotiated;}
    private void authenticate(HttpURLConnection c){
        for(Map.Entry<String,String> header:MediaRoute.apiHeaders(key,instance,negotiated,coordinator).entrySet())c.setRequestProperty(header.getKey(),header.getValue());
    }
    private HttpURLConnection connection(String path, String method) throws Exception {
        HttpURLConnection c=(HttpURLConnection)new URL(endpoint.api(path)).openConnection();
        c.setInstanceFollowRedirects(false); c.setConnectTimeout(5000);c.setReadTimeout(15000);
        c.setRequestMethod(method);authenticate(c);c.setUseCaches(false);
        return c;
    }
    /** A bounded actual cache read/write probe; no audio device is opened. */
    public boolean storageReady(){
        File probe=null,published=null;
        try{
            mediaCache.prepareReadinessProbe();
            probe=File.createTempFile(".ready-",".tmp",cache);byte[] value=new byte[16];new java.security.SecureRandom().nextBytes(value);
            try(FileOutputStream out=new FileOutputStream(probe)){out.write(value);out.getFD().sync();}
            published=new File(cache,probe.getName()+".published");if(!probe.renameTo(published))return false;
            byte[] found=new byte[16];try(FileInputStream in=new FileInputStream(published)){if(in.read(found)!=16||in.read()!=-1)return false;}
            return MessageDigest.isEqual(value,found)&&published.delete();
        }catch(Exception failure){return false;}finally{if(probe!=null)probe.delete();if(published!=null)published.delete();}
    }
    public JSONObject json(String path, JSONObject body) throws Exception {
        return json(path,body,false);
    }
    public JSONObject controlJson(String path,JSONObject body)throws Exception{
        return json(path,body,true);
    }
    int claimPlaybackStart(String room,String song,String request)throws Exception{
        JSONObject receipt=controlJson(PLAYBACK_START,playbackStartBody(room,song,request));
        Object lease=receipt.opt("lease_ms");
        long millis=lease instanceof Integer||lease instanceof Long?((Number)lease).longValue():0;
        if(!Boolean.TRUE.equals(receipt.opt("accepted"))||millis<=0||millis>PlaybackStartClaim.MAX_LEASE_MS)
            throw new IOException("invalid_playback_start_receipt");
        return (int)millis;
    }
    void releasePlaybackStart(String room,String song,String request)throws Exception{
        JSONObject receipt=controlJson(PLAYBACK_START,playbackStartBody(room,song,request).put("release",true));
        if(!Boolean.TRUE.equals(receipt.opt("accepted")))throw new IOException("invalid_playback_release_receipt");
    }
    private static JSONObject playbackStartBody(String room,String song,String request)throws Exception{
        return new JSONObject().put("room_id",room).put("song",song).put("request_id",request);
    }
    boolean closeParty(String room)throws Exception{
        return reconcileRoomClose(room,this::activeRoomId,()->{
            JSONObject receipt=controlJson("/v1/party/close",new JSONObject().put("room_id",room));
            return Boolean.TRUE.equals(receipt.opt("closed"));
        });
    }
    private String activeRoomId()throws Exception{
        JSONObject party=controlJson("/v1/party",null);
        if(Boolean.FALSE.equals(party.opt("active"))){
            if(!coordinator&&!Boolean.TRUE.equals(party.opt("nas_online")))throw new IOException("party_state_unavailable");
            return "";
        }
        String room=party.optString("room_id");
        if(!Boolean.TRUE.equals(party.opt("active"))||!room.matches("[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}"))
            throw new IOException("invalid_party_state");
        return room;
    }
    static boolean reconcileRoomClose(String room,java.util.concurrent.Callable<String> read,java.util.concurrent.Callable<Boolean> write)throws Exception{
        if(room.isEmpty())return false;
        if(!room.equals(read.call()))return true;
        try{if(Boolean.TRUE.equals(write.call()))return true;}
        catch(InterruptedException interrupted){Thread.currentThread().interrupt();throw interrupted;}
        catch(Exception unconfirmed){/* 回执不明时，只查询原房间是否仍然有效。 */}
        return !room.equals(read.call());
    }
    TvUpdateSpec televisionUpdate() throws Exception {
        if (!negotiated || !coordinator) return null;
        HttpURLConnection request = connection("/v1/tv/update", "GET");
        request.setConnectTimeout(2000);
        request.setReadTimeout(2500);
        long deadline = System.nanoTime() + 4_000_000_000L;
        try {
            int status = request.getResponseCode();
            if (status == 404) return null;
            if (status != 200) throw new HttpFailure(status);
            try (InputStream input = request.getInputStream(); ByteArrayOutputStream bytes = new ByteArrayOutputStream()) {
                byte[] buffer = new byte[1024];
                int count;
                while ((count = input.read(buffer)) != -1) {
                    if (System.nanoTime() > deadline || bytes.size() + count > 4096)
                        throw new IOException("invalid_update_manifest");
                    bytes.write(buffer, 0, count);
                }
                JSONObject result = new JSONObject(bytes.toString("UTF-8"));
                return TvUpdateSpec.checked(result.get("version_code"), result.get("version_name"),
                    result.get("bytes"), result.get("sha256"), result.get("url"));
            }
        } finally {
            request.disconnect();
        }
    }
    void downloadTelevisionUpdate(TvUpdateSpec release, File target, BooleanSupplier cancelled) throws Exception {
        if (!negotiated || !coordinator || cancelled.getAsBoolean()) throw new IOException("update_cancelled");
        HttpURLConnection request = connection(TvUpdateSpec.APK_PATH, "GET");
        request.setConnectTimeout(3000);
        request.setReadTimeout(5000);
        request.setRequestProperty("Accept-Encoding", "identity");
        request.setRequestProperty("If-Match", "\"" + release.sha256 + "\"");
        long deadline = System.nanoTime() + 90_000_000_000L;
        try {
            int status = request.getResponseCode();
            if (status != 200) throw new HttpFailure(status);
            long length = request.getContentLengthLong();
            if (length >= 0 && length != release.bytes) throw new IOException("invalid_update_bytes");
            try (InputStream input = request.getInputStream(); FileOutputStream output = new FileOutputStream(target)) {
                release.copyVerified(input, output, () -> cancelled.getAsBoolean() || System.nanoTime() > deadline);
                output.getFD().sync();
            }
        } finally {
            request.disconnect();
        }
    }
    private JSONObject json(String path, JSONObject body,boolean immediate) throws Exception {
        HttpURLConnection c=connection(path,body==null?"GET":"POST");
        if(immediate){c.setConnectTimeout(2000);c.setReadTimeout(2500);}
        boolean watch=path.startsWith("/v1/party?after=");
        boolean timeSource=watch||path.equals("/v1/status")||path.equals("/v1/party")||path.equals("/v1/jobs");
        long requestedAt=timeSource?serverClock.elapsedMillis():0;
        try {
            if (body!=null) {
                byte[] bytes=body.toString().getBytes("UTF-8");
                int limit=path.equals("/v1/tv/diagnostics")?24576:4096;
                if (bytes.length>limit) throw new IOException("request_too_large");
                c.setDoOutput(true);c.setRequestProperty("Content-Type","application/json");
                c.setFixedLengthStreamingMode(bytes.length);
                try(OutputStream out=c.getOutputStream()){out.write(bytes);}
            }
            int status=c.getResponseCode();
            if (status<200 || status>=300){
                if(status==409&&(watch||path.equals("/v1/tv/readiness")||path.equals(PLAYBACK_START)||path.equals(PLAYBACK_REPORT)))throw playbackConflict(c);
                throw new HttpFailure(status);
            }
            long receivedAt=timeSource?serverClock.elapsedMillis():0;
            try(InputStream in=c.getInputStream();ByteArrayOutputStream out=new ByteArrayOutputStream()) {
                byte[] b=new byte[8192];int count;
                long began=System.nanoTime();
                while((count=in.read(b))!=-1){
                    if(immediate&&System.nanoTime()-began>2500000000L)throw new java.net.SocketTimeoutException();
                    if(out.size()+count>1048576)throw new IOException("response_too_large");
                    out.write(b,0,count);
                }
                JSONObject value=new JSONObject(out.toString("UTF-8"));
                if(timeSource)serverClock.observe(c.getDate(),requestedAt,receivedAt);
                return value;
            }
        } finally {c.disconnect();}
    }
    private static HttpFailure playbackConflict(HttpURLConnection request){
        try(InputStream in=request.getErrorStream();ByteArrayOutputStream out=new ByteArrayOutputStream()){
            if(in!=null){
                byte[] buffer=new byte[256];
                int count;
                while((count=in.read(buffer))!=-1){
                    if(out.size()+count>1024)return new HttpFailure(409);
                    out.write(buffer,0,count);
                }
                String code=new JSONObject(out.toString("UTF-8")).optString("code");
                switch(code){
                    case "song_unavailable":case "room_changed":case "tv_instance_changed":
                    case "playback_start_expired":case "playback_start_released":
                        return new HttpFailure(409,code);
                }
            }
        }catch(Exception ignored){}
        return new HttpFailure(409);
    }
    public byte[] image(String path) throws Exception {
        HttpURLConnection c=connection(path,"GET");
        c.setConnectTimeout(2000);c.setReadTimeout(2500);
        try {
            if(c.getResponseCode()!=200 || !"image/png".equals(c.getContentType()))throw new IOException("qr_unavailable");
            try(InputStream in=c.getInputStream();ByteArrayOutputStream out=new ByteArrayOutputStream()){
                byte[] bytes=new byte[8192];int n;
                while((n=in.read(bytes))!=-1){if(out.size()+n>262144)throw new IOException("qr_budget_exceeded");out.write(bytes,0,n);}
                return out.toByteArray();
            }
        } finally {c.disconnect();}
    }
    private final Set<String> audioTransfers=new HashSet<>();
    private final Object videoTransfers=new Object(),backgroundTransfers=new Object();
    public File download(JSONObject media, AtomicBoolean cancel) throws Exception {
        String sha=media.getString("sha256");
        // 同一摘要的下载和解码共同占用一个写入位置，其他音轨可同时校验。
        synchronized(audioTransfers){
            for(;;){
                if(cancel.get()||Thread.currentThread().isInterrupted())throw new IOException("cancelled");
                if(audioTransfers.add(sha))break;
                audioTransfers.wait(50);
            }
        }
        try{return downloadMedia(media,cancel,false);}
        finally{
            synchronized(audioTransfers){
                audioTransfers.remove(sha);
                audioTransfers.notifyAll();
            }
        }
    }
    public File downloadVideo(JSONObject media, AtomicBoolean cancel) throws Exception {
        synchronized(videoTransfers){return downloadMedia(media,cancel,true);}
    }
    public File downloadBackground(JSONObject media,AtomicBoolean cancel)throws Exception{
        synchronized(backgroundTransfers){return downloadBackgroundMedia(media,cancel);}
    }
    private File downloadBackgroundMedia(JSONObject media,AtomicBoolean cancel)throws Exception{
        String hash=media.getString("sha256"),path=media.getString("url"),encoding=media.getString("encoding");
        long size=media.getLong("bytes");
        if(!hash.matches("[a-f0-9]{64}")||size<33||size>12L*1024*1024
                ||!("jpeg".equals(encoding)||"png".equals(encoding))||!MediaRoute.kind(path).equals("background"))
            throw new IOException("invalid_background");
        File target=new File(cache,hash+("jpeg".equals(encoding)?".jpg":".png"));
        MediaTransfer.Verifier verify=file->BackdropImage.verify(file,encoding);
        File found=MediaTransfer.existing(target,size,hash,verify,cancel,mediaCache);if(found!=null)return found;
        return MediaTransfer.download(target,size,hash,routes(media,path,"background"),route->openMedia(route,size),verify,cancel,mediaCache);
    }
    public boolean manifestValid(JSONObject job){
        if(!coordinator||(!job.has("media")&&!job.optString("state").equals("ready")))return true;
        try{
            if(job.optBoolean("simulated")||!job.getString("version").matches("[a-f0-9]{64}"))return false;
            JSONObject t=job.getJSONObject("timeline"),m=job.getJSONObject("media"),a=m.getJSONObject("original"),b=m.getJSONObject("instrumental");
            if(a.optString("encoding").equals("aac_lc_m4a")||b.optString("encoding").equals("aac_lc_m4a")){
                return t.getInt("sample_rate")==48000&&compactValid(a,t.getLong("frames"),t.getLong("duration_ms"))
                    &&compactValid(b,t.getLong("frames"),t.getLong("duration_ms"))&&a.getLong("bitrate")==b.getLong("bitrate");
            }
            return t.getInt("sample_rate")==48000&&a.getInt("sample_rate")==48000&&b.getInt("sample_rate")==48000&&a.getInt("channels")==2&&b.getInt("channels")==2
                &&a.getString("sha256").matches("[a-f0-9]{64}")&&b.getString("sha256").matches("[a-f0-9]{64}")
                &&MediaTimeline.valid(t.getLong("frames"),t.getLong("duration_ms"),a.getLong("bytes"),b.getLong("bytes"),a.getDouble("duration_seconds"),b.getDouble("duration_seconds"));
        }catch(Exception invalid){return false;}
    }
    private static boolean compactValid(JSONObject spec,long frames,long duration)throws org.json.JSONException{
        return spec.getString("encoding").equals("aac_lc_m4a")&&spec.getInt("sample_rate")==48000&&spec.getInt("channels")==2
            &&spec.getString("sha256").matches("[a-f0-9]{64}")&&spec.getLong("bytes")>=48&&spec.getLong("bytes")<=134217728
            &&MediaTimeline.compact(frames,duration,spec.getLong("frames"),spec.getLong("encoder_delay"),spec.getLong("encoder_padding"),
                spec.getLong("bitrate"),spec.getDouble("duration_seconds"));
    }
    public boolean cached(JSONObject media,boolean video){
        try{
            String sha=media.getString("sha256");if(!sha.matches("[a-f0-9]{64}"))return false;
            File f=new File(cache,sha+(video?".mp4":".wav"));
            if(!video&&media.optString("encoding").equals("aac_lc_m4a"))
                return CompactAudioDecoder.cached(f,new File(cache,sha+".pcm"),media.getLong("frames"),media.getLong("encoder_delay"),media.getLong("encoder_padding"));
            return f.isFile()&&f.length()==media.getLong("bytes");
        }catch(Exception e){return false;}
    }
    public boolean cachedBackground(JSONObject media){
        String sha=media.optString("sha256"),encoding=media.optString("encoding");
        if(!sha.matches("[a-f0-9]{64}")||!("jpeg".equals(encoding)||"png".equals(encoding)))return false;
        File image=new File(cache,sha+("jpeg".equals(encoding)?".jpg":".png"));
        return image.isFile()&&image.length()==media.optLong("bytes");
    }
    boolean hasMediaRoute(JSONObject media){
        return usableMediaRoutes(media).length>0;
    }
    boolean hasNewMediaRoute(JSONObject attempted,JSONObject latest){
        if(attempted==latest)return false;
        MediaRoute[] previous=usableMediaRoutes(attempted);
        for(MediaRoute candidate:usableMediaRoutes(latest)){
            boolean known=Arrays.stream(previous).anyMatch(route->route.coordinator==candidate.coordinator
                &&route.url.equals(candidate.url)&&route.header.equals(candidate.header)
                &&route.credential.equals(candidate.credential));
            if(!known)return true;
        }
        return false;
    }
    private MediaRoute[] usableMediaRoutes(JSONObject media){
        if(media==null)return new MediaRoute[0];
        try{
            String path=media.getString("url");
            return routes(media,path,MediaRoute.kind(path));
        }catch(Exception unavailable){return new MediaRoute[0];}
    }
    private File downloadMedia(JSONObject media, AtomicBoolean cancel,boolean video) throws Exception {
        String sha=media.getString("sha256"),path=media.getString("url");long size=media.getLong("bytes");
        if (!sha.matches("[a-f0-9]{64}") || size<48 || size>(video?134217728L:LIMIT))throw new IOException("invalid_media");
        String kind=MediaRoute.kind(path);
        boolean compact=!video&&media.optString("encoding").equals("aac_lc_m4a");
        if(video){if(!kind.equals("video") || !media.getString("encoding").matches("h264_mp4_(video_only|silent_clock)"))throw new IOException("invalid_media");}
        else if(!Arrays.asList("original","instrumental").contains(kind)
                || media.getInt("sample_rate")!=48000 || media.getInt("channels")!=2
                || !(compact?compactValid(media,media.getLong("frames"),Math.round(media.getDouble("duration_seconds")*1000)):
                    media.getString("encoding").equals("pcm_s16le_wav")))throw new IOException("invalid_media");
        if(compact){
            File decoded=CompactAudioDecoder.existing(cache,sha,media.getLong("frames"),media.getLong("encoder_delay"),media.getLong("encoder_padding"),cancel,mediaCache);
            if(decoded!=null)return decoded;
        }
        File target=new File(cache,sha+(video?".mp4":compact?".m4a":".wav"));
        MediaTransfer.Verifier verify=partial->{if(!video)try(WavSource source=new WavSource(partial)){} };
        if(compact)verify=partial->{};
        // Cached songs remain usable when their old network tickets expire.
        // Validate local bytes before parsing any route or opening a socket.
        File existing=MediaTransfer.existing(target,size,sha,verify,cancel,mediaCache);
        if(existing==null){
            MediaRoute[] routes=routes(media,path,kind);
            existing=MediaTransfer.download(target,size,sha,routes,route->openMedia(route,size),verify,cancel,mediaCache);
        }
        return compact?CompactAudioDecoder.decode(existing,sha,media.getLong("frames"),media.getLong("encoder_delay"),media.getLong("encoder_padding"),cancel,mediaCache):existing;
    }
    private MediaRoute[] routes(JSONObject media,String path,String kind)throws Exception{
        JSONArray sources=media.optJSONArray("sources");
        if(sources==null)return new MediaRoute[]{MediaRoute.local(endpoint,path,kind)};
        if(!coordinator||sources.length()<1||sources.length()>3)throw new IOException("invalid_media_sources");
        List<MediaRoute> routes=new ArrayList<>();
        long now=serverSeconds();
        for(int i=0;i<sources.length();i++){
            try{routes.add(mediaRoute(sources.getJSONObject(i),now,kind));}
            catch(IOException|org.json.JSONException ignored){}
        }
        if(routes.isEmpty())throw new IOException("invalid_media_sources");
        return routes.toArray(new MediaRoute[0]);
    }
    private MediaRoute mediaRoute(JSONObject source,long now,String kind)throws IOException,org.json.JSONException{
        Iterator<String> keys=source.keys();
        while(keys.hasNext())if(!Arrays.asList("origin","url","header","credential","expires").contains(keys.next()))throw new IOException("invalid_media_sources");
        if(source.optString("origin").isEmpty()){
            if(source.has("header")||source.has("credential")||source.has("expires"))throw new IOException("invalid_media_sources");
            return MediaRoute.local(endpoint,source.getString("url"),kind);
        }
        return MediaRoute.worker(source.getString("origin"),source.getString("url"),source.getString("header"),source.getString("credential"),source.getLong("expires"),now,kind);
    }
    private InputStream openMedia(MediaRoute route,long size)throws Exception{
        final HttpURLConnection c=(HttpURLConnection)new URL(route.url).openConnection();
        c.setInstanceFollowRedirects(false);c.setConnectTimeout(3000);c.setReadTimeout(5000);c.setRequestMethod("GET");c.setUseCaches(false);
        // The Mac receives only the scoped media ticket. A coordinator key can
        // never be forwarded to an origin named by a media description.
        for(Map.Entry<String,String> header:route.headers(key,instance,negotiated,coordinator).entrySet())c.setRequestProperty(header.getKey(),header.getValue());
        try{
            if(c.getResponseCode()!=200||(c.getContentLengthLong()>=0&&c.getContentLengthLong()!=size))throw new IOException("media_download_failed");
            return new FilterInputStream(c.getInputStream()){@Override public void close()throws IOException{try{super.close();}finally{c.disconnect();}}};
        }catch(Exception failure){c.disconnect();throw failure;}
    }
}
