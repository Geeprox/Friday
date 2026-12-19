package local.friday.ktv;

import java.io.*;
import java.nio.file.*;
import java.security.MessageDigest;
import java.util.*;
import java.util.concurrent.atomic.AtomicBoolean;

/** No sockets, Android audio, account data, device or service is created. */
public final class CoordinatorClientTest {
    private static void check(boolean value,String message){if(!value)throw new AssertionError(message);}
    private interface Checked {void run()throws Exception;}
    private static void refused(Checked action)throws Exception{try{action.run();throw new AssertionError("expected refusal");}catch(IOException expected){}}
    public static void main(String[] args)throws Exception{
        KtvEndpoint nas=KtvEndpoint.parse("https://nas.example.invalid/ktv/");
        check(nas.base.equals("https://nas.example.invalid/ktv"),"HTTPS endpoint prefix");
        check(nas.api("/v1/party").equals("https://nas.example.invalid/ktv/v1/party"),"prefix retained");
        check(KtvEndpoint.parse("http://127.0.0.1:9876/ktv").base.endsWith("/ktv"),"private LAN prefix");
        for(String value:new String[]{"http://nas.example.invalid:9876","http://198.51.100.2:9876","http://127.0.0.1:80","http://127.00.0.1:9876","https://user@example.invalid/ktv","https://nas.example.invalid/../admin","https://nas.example.invalid/ktv?q=1","https://nas.example.invalid/%2fadmin","https://nas.example.invalid/ktv#secret"})refused(()->KtvEndpoint.parse(value));
        for(String value:new String[]{"//other.example.invalid/v1/party","/v1/../source","/v1/jobs/%2e%2e","/v1/jobs/a#x","/v1/jobs/a\\b"})refused(()->nas.api(value));
        check(nas.api("/v1/party/events?after=1&wait=20").contains("?after=1"),"bounded event path is representable");
        String path="/v1/jobs/00000000-0000-0000-0000-000000000001/media/original",ticket="1000000900."+String.join("",Collections.nCopies(43,"a"));
        MediaRoute cache=MediaRoute.local(nas,path,"original"),worker=MediaRoute.worker("http://10.77.0.2:9876",path,"X-KTV-Media",ticket,1000000900,1000000000,"original");
        check(cache.coordinator&&cache.credential.isEmpty(),"cache carries only configured authority");
        check(!worker.coordinator&&worker.header.equals("X-KTV-Media")&&worker.credential.equals(ticket),"worker media scope");
        Map<String,String> directHeaders=worker.headers("synthetic-control-secret","instance",true,true);check(directHeaders.size()==1&&ticket.equals(directHeaders.get("X-KTV-Media")),"production authorization policy never forwards control secret or TV identity to a worker");
        Map<String,String> nasHeaders=cache.headers("synthetic-tv-secret","instance",true,true);check(nasHeaders.size()==2&&!nasHeaders.containsKey("X-KTV-Key")&&nasHeaders.containsKey("X-KTV-TV-Key"),"NAS and legacy control authority stay separate");
        refused(()->MediaRoute.worker("https://other.example.invalid",path,"X-KTV-Media",ticket,1000000900,1000000000,"original"));
        refused(()->MediaRoute.worker("http://127.0.0.1:9876",path,"X-KTV-Media",ticket,1000000900,1000000000,"original"));
        refused(()->MediaRoute.worker("http://10.77.0.2:9876","/v1/source/settings","X-KTV-Media",ticket,1000000900,1000000000,"original"));
        refused(()->MediaRoute.worker("http://10.77.0.2:9876",path,"X-KTV-Key",ticket,1000000900,1000000000,"original"));
        refused(()->MediaRoute.worker("http://10.77.0.2:9876",path,"X-KTV-Media",ticket,1000000000,1000000000,"original"));
        refused(()->MediaRoute.worker("http://10.77.0.2:9876",path,"X-KTV-Media",ticket,1000001000,1000000000,"original"));
        refused(()->MediaRoute.local(nas,path,"instrumental"));

        CoordinatorSession session=new CoordinatorSession();check(session.claimOpen(true,true,0).isEmpty(),"poll cannot authorize an unopened session");session.requestOpen();
        check(session.claimOpen(false,true,0).isEmpty(),"background cannot open");String request=session.claimOpen(true,true,0);check(!request.isEmpty(),"explicit app start");
        check(session.claimOpen(true,true,10).isEmpty(),"backoff");
        for(long at:new long[]{1000,4000,9000,17000})check(session.claimOpen(true,true,at).equals(request),"retry same idempotency key");
        check(session.slow()&&session.claimOpen(true,true,26000).isEmpty(),"slow path still waits for the retry interval");
        session.refused(request,503);
        check(session.claimOpen(true,true,27000).equals(request),"a service that starts late still gets the original request");
        check(session.claimOpen(true,true,36999).isEmpty()&&session.claimOpen(true,true,37000).equals(request),"late retries stay paced");
        session.refused("stale",409);
        check(session.refusal()==0,"an old reply cannot suspend a new request");
        session.refused(request,410);
        check(session.refusal()==410&&session.claimOpen(true,true,70000).isEmpty(),"a closed room cannot be automatically revived");
        session.retry();
        check(session.claimOpen(true,true,71000).equals(request),"manual retry preserves idempotency after a lost reply");
        check(!session.acknowledged("stale")&&session.pending(),"unrelated reply cannot consume the request");
        check(session.acknowledged(request)&&!session.pending(),"ACK consumes authorization");
        check(session.claimOpen(true,true,80000).isEmpty(),"poll cannot reopen after ACK");
        session.requestOpen();session.closed();session.retry();
        check(session.claimOpen(true,true,70000).isEmpty(),"closed session cannot reopen without a new request");

        PlaybackReportThrottle reports=new PlaybackReportThrottle();
        check(reports.shouldSend(1,"paused",false,0)&&reports.shouldSend(1,"paused",false,150),"failed receipt is still due");
        reports.accepted(1,"paused",150);
        check(!reports.shouldSend(1,"paused",false,3149)&&reports.shouldSend(1,"paused",false,3150),"idle heartbeat has a bounded interval");
        check(reports.shouldSend(1,"paused with confirmed mute",false,300),"new mute confirmation must bypass interval");
        check(reports.shouldSend(1,"playing",true,300),"play start is immediate");
        reports.accepted(1,"playing",300);
        check(!reports.shouldSend(1,"playing",true,1299)&&reports.shouldSend(1,"playing",true,1300),"position-only changes use a one second heartbeat");
        check(reports.shouldSend(1,"playing with confirmed mute",true,801),"new controls are immediate during playback");
        check(reports.shouldSend(2,"paused",false,200),"reconnected controls establish a new receipt");

        CoordinatorStatus status=new CoordinatorStatus();
        check(status.text(0,false,false).isEmpty(),"新房间须先有房间回包");
        status.observeRoom(100,false,false);
        check(status.text(100,false,false).equals("正在准备点歌二维码…"),"房间回包不能提前确认电视已显示二维码");
        check(status.text(100,true,false).equals("房间已就绪"),"本场二维码显示后才确认就绪");
        check(status.text(6101,true,false).equals("房间已就绪"),"连续个别读取超时不让就绪文案闪动");
        check(status.text(12100,true,false).equals("正在重新连接房间…"),"持续失联仍须显示重连");
        check(status.text(12100,true,true).contains("本地播放继续"),"持续失联仍显示本地播放");
        check(!status.disconnected(12099)&&status.disconnected(12100),"超时后撤掉旧二维码");
        status.rejectCredentials();
        check(status.disconnected(200)&&status.text(200,true,false).contains("密钥"),"拒绝凭据时立即撤销就绪");
        status.observeRoom(300,false,false);
        check(!status.disconnected(300)&&status.text(300,false,false).contains("二维码"),"服务恢复后重新获取二维码");
        status.dependencies(false,true,false,true,true);
        check(status.text(7000,true,false).contains("点歌服务"),"二维码可用时也要识别离线的制作服务");
        status.dependencies(false,false,true,true,true);
        check(status.text(7200,true,false).contains("曲库存储"),"存储未连通");
        status.dependencies(false,true,true,false,true);
        check(status.text(7400,true,false).contains("电视连接"),"等待电视首次心跳");
        status.dependencies(true,true,true,true,true);
        status.observeRoom(13000,true,false);
        check(status.text(16001,true,false).equals("房间已就绪"),"一条异常回包不能自行变成持续异常");
        status.observeRoom(15999,true,false);
        check(status.text(15999,true,false).equals("房间已就绪"),"本轮电视能力短暂为不可用不闪动");
        status.observeRoom(16000,false,false);
        check(status.text(16000,true,false).equals("房间已就绪"),"短暂的电视输出变化已恢复");
        status.observeRoom(18000,true,false);
        status.observeRoom(21000,true,false);
        check(status.text(21000,true,false).equals("电视暂时无法播放"),"持续输出异常给出明确状态");
        status.observeRoom(22000,false,true);
        status.observeRoom(25000,false,true);
        check(status.text(25000,true,false).equals("电视存储暂不可用"),"持续存储异常给出明确状态");
        status.observeRoom(26000,false,false);
        check(status.text(26000,true,false).equals("房间已就绪"),"电视能力恢复后回到已就绪");
        check(status.text(26000,false,false).equals("正在准备点歌二维码…"),"真换码时显示准备新二维码");
        status.reset();
        check(status.text(27000,true,false).isEmpty(),"换房或连接后丢弃旧证据");

        PlaybackTimeline timeline=new PlaybackTimeline("","","");check(timeline.start("song","edition",true),"first performance");String epoch=timeline.epoch();check(!timeline.start("song","edition",false)&&epoch.equals(timeline.epoch()),"pause/resume and route recovery retain timeline");check(timeline.start("song","edition",true)&&!epoch.equals(timeline.epoch()),"same-song replay even at time zero changes epoch");epoch=timeline.epoch();check(timeline.start("song","new-edition",false)&&!epoch.equals(timeline.epoch()),"changed edition invalidates calibration");PlaybackTimeline restored=new PlaybackTimeline(timeline.epoch(),timeline.song(),timeline.media());check(!restored.start("song","new-edition",false)&&restored.epoch().equals(timeline.epoch()),"persistent timeline proof");
        check(MediaTimeline.valid(48000,1000,192044,192044,1,1),"exact PCM timeline");check(MediaTimeline.valid(48000,1000,192044,192048,1,48001/48000.0),"bounded equivalent tail");check(!MediaTimeline.valid(48000,1000,192044,250000,1,1),"mismatched stem timeline");check(!MediaTimeline.valid(48000,1000,192044,192044,Double.NaN,1),"nonfinite duration");
        Set<String> seen=new HashSet<>();String privateKey=String.join("",Collections.nCopies(43,"x")),profile=ProvisionedConnection.fingerprint("nas",nas.base,privateKey);
        check(profile.equals("2f31dbf920e06f5d55687db99eab9be275809e7ce33c52b34b7bb11d5cd39b84"),"Python/Android provisioning fingerprint fixture");
        check(ProvisionedConnection.shouldApply("nas",profile,nas.base,privateKey,seen),"new explicit NAS profile may migrate");seen.add(profile);
        check(!ProvisionedConnection.shouldApply("nas",profile,nas.base,privateKey,seen),"same private APK cannot undo a later manual setting");
        check(!ProvisionedConnection.shouldApply("portable","","","",seen),"portable update preserves household prefs");
        check(!ProvisionedConnection.shouldApply("mac",profile,nas.base,privateKey,new HashSet<>()),"legacy defaults cannot silently migrate an existing setting");
        String legacyOrigin="http://192.168.1.2:8769",legacyProfile=ProvisionedConnection.fingerprint("mac",legacyOrigin,privateKey);
        check(ProvisionedConnection.shouldSeedLegacy("mac",legacyProfile,legacyOrigin,privateKey,false,false),"persist legacy compiled defaults before a later portable update");
        check(!ProvisionedConnection.shouldSeedLegacy("mac",legacyProfile,legacyOrigin,privateKey,true,true),"preserve a complete manual or migrated connection");
        check(!ProvisionedConnection.shouldSeedLegacy("mac",legacyProfile,legacyOrigin,privateKey,true,false),"do not fill a partially configured origin with an unrelated key");
        check(!ProvisionedConnection.shouldSeedLegacy("mac",legacyProfile,legacyOrigin,privateKey,false,true),"do not replace a separately configured key");
        check(!ProvisionedConnection.shouldSeedLegacy("portable",legacyProfile,legacyOrigin,privateKey,false,false),"portable builds never seed household values");
        check(!ProvisionedConnection.shouldSeedLegacy("nas",legacyProfile,legacyOrigin,privateKey,false,false),"NAS migration retains its independent explicit-once policy");
        check(!ProvisionedConnection.shouldSeedLegacy("mac",legacyProfile,legacyOrigin+"/other",privateKey,false,false),"legacy seed binds the exact canonical connection");
        check(!ProvisionedConnection.shouldSeedLegacy("mac",legacyProfile,legacyOrigin,privateKey+"x",false,false),"legacy seed binds the existing local key");
        check(!ProvisionedConnection.shouldApply("nas",profile,nas.base+"/other",privateKey,new HashSet<>()),"fingerprint binds origin and secret");
        String newer=ProvisionedConnection.fingerprint("nas",nas.base+"/new",privateKey);check(ProvisionedConnection.shouldApply("nas",newer,nas.base+"/new",privateKey,seen),"new explicit profile is independent");seen.add(newer);
        check(!ProvisionedConnection.shouldApply("nas",profile,nas.base,privateKey,seen),"rolling back an already-seen older profile preserves manual choices");

        Path temporary=Files.createTempDirectory("ktv-coordinator-client-");
        try{
            File root=temporary.toFile();MediaCache mediaCache=new MediaCache(root,1024*1024);byte[] data=new byte[80];for(int i=0;i<data.length;i++)data[i]=(byte)i;String sha=MediaTransfer.hex(MessageDigest.getInstance("SHA-256").digest(data));File target=new File(root,sha+".wav");
            List<MediaRoute> opened=new ArrayList<>();int[] verified={0};
            File ready=MediaTransfer.download(target,data.length,sha,new MediaRoute[]{cache,worker},route->{opened.add(route);if(route.coordinator)throw new IOException("cache_pending");return new ByteArrayInputStream(data);},file->{verified[0]++;check(file.length()==data.length,"whole bytes before publish");},new AtomicBoolean(),mediaCache);
            check(ready.equals(target)&&target.isFile()&&opened.equals(Arrays.asList(cache,worker)),"NAS cache failure falls back directly without archive wait");check(verified[0]==1,"format verified");check(!new File(root,sha+".part").exists(),"partial cleaned");
            opened.clear();MediaTransfer.download(target,data.length,sha,new MediaRoute[]{worker},route->{opened.add(route);throw new AssertionError("cache should be verified locally");},file->{verified[0]++;},new AtomicBoolean(),mediaCache);check(opened.isEmpty()&&verified[0]==2,"existing cache gets hash and format verification");
            check(MediaTransfer.existing(target,data.length,sha,file->{},new AtomicBoolean(),mediaCache).equals(target),"offline cache validation needs no current network ticket or route");
            check(target.delete(),"remove fixture");opened.clear();byte[] broken=data.clone();broken[8]++;
            MediaTransfer.download(target,data.length,sha,new MediaRoute[]{cache,worker},route->{opened.add(route);return new ByteArrayInputStream(route.coordinator?broken:data);},file->{},new AtomicBoolean(),mediaCache);check(opened.size()==2&&MediaTransfer.hash(target).equals(sha),"bad first SHA never poisons published cache");
            check(target.delete(),"remove fixture");AtomicBoolean cancelled=new AtomicBoolean();opened.clear();
            refused(()->MediaTransfer.download(target,data.length,sha,new MediaRoute[]{cache,worker},route->{opened.add(route);cancelled.set(true);return new ByteArrayInputStream(data);},file->{},cancelled,mediaCache));check(opened.size()==1&&!target.exists()&&!new File(root,sha+".part").exists(),"cancel prevents fallback and publication");
            refused(()->MediaTransfer.download(target,data.length,sha,new MediaRoute[]{worker},route->new ByteArrayInputStream(data),file->{throw new IOException("wrong_format");},new AtomicBoolean(),mediaCache));check(!target.exists(),"matching hash alone cannot bypass media format validation");
            MediaTransfer.download(target,data.length,sha,new MediaRoute[]{worker},route->{
                MediaCache reconnected=new MediaCache(root,1024*1024);
                check(Arrays.stream(root.listFiles()).anyMatch(file->file.getName().endsWith(".part")),"reconnect must not erase another active client's partial");
                MediaTransfer.download(target,data.length,sha,new MediaRoute[]{worker},second->new ByteArrayInputStream(data),file->{},new AtomicBoolean(),reconnected);
                return new ByteArrayInputStream(data);
            },file->{},new AtomicBoolean(),mediaCache);
            check(target.isFile()&&MediaTransfer.hash(target).equals(sha),"overlapping clients atomically publish the same verified edition");
            check(Arrays.stream(root.listFiles()).noneMatch(file->file.getName().endsWith(".part")),"every owned partial is cleaned");
            File orphan=new File(root,sha+"-00000000000000000000000000000001.part");Files.write(orphan.toPath(),new byte[]{1,2});new MediaCache(root,1024*1024);check(!orphan.exists(),"unowned partials from an interrupted process are reclaimed");
        }finally{try(java.util.stream.Stream<Path> files=Files.walk(temporary)){files.sorted(Comparator.reverseOrder()).forEach(p->{try{Files.deleteIfExists(p);}catch(IOException failure){throw new RuntimeException(failure);}});}}
        System.out.println("CoordinatorClientTest passed: endpoint/TLS boundaries, media-only routes, verified cache/direct fallback, cancellation, explicit start, readiness and playback epochs; no sockets/audio");
    }
}
