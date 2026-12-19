package local.friday.ktv;

import android.graphics.*;
import android.graphics.drawable.Drawable;

/** 仅在边界变化时计算舞台侧光。静止画面无需定时器、位图解码和逐帧分配。 */
final class StageLight extends Drawable {
    private final Paint wash=new Paint(Paint.DITHER_FLAG);
    private final Paint rim=new Paint(Paint.DITHER_FLAG);
    private final Paint pool=new Paint(Paint.DITHER_FLAG);
    private final Paint filament=new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint[] layers={wash,rim,pool};
    private final Path[] curves=new Path[19];

    @Override protected void onBoundsChange(Rect r){
        int w=r.width(), h=r.height();
        if(w<=0||h<=0)return;
        wash.setShader(new LinearGradient(0,0,w,h,
            new int[]{0xff120f15,0xff23161d,0xff592929,0xff241419},
            new float[]{0,.46f,.83f,1},Shader.TileMode.CLAMP));
        rim.setShader(new RadialGradient(w*.86f,-h*.12f,h*.93f,
            new int[]{0xffffc389,0x9ee77839,0x00d95827},new float[]{0,.35f,1},Shader.TileMode.CLAMP));
        pool.setShader(new RadialGradient(w*.67f,h*1.22f,h*.64f,0xe6ff9548,0x00c94f31,Shader.TileMode.CLAMP));
        filament.setStyle(Paint.Style.STROKE);
        filament.setStrokeWidth(Math.max(.8f,w/2000f));
        filament.setShader(new LinearGradient(0,0,w,0,
            new int[]{0x00ffbb73,0x34ff9658,0xabffcc93,0x12ffae68},null,Shader.TileMode.CLAMP));
        for(int i=0;i<curves.length;i++){
            float t=i/(float)(curves.length-1);
            Path path=curves[i]=new Path();
            path.moveTo(0,h*(.82f+t*.16f));
            path.cubicTo(w*.42f,h*(1.12f-t*.44f),w*.73f,h*(.48f+t*.75f),w,h*(.78f-t*.23f));
        }
    }

    @Override public void draw(Canvas canvas){
        Rect r=getBounds();
        if(r.isEmpty())return;
        canvas.save();
        canvas.translate(r.left,r.top);
        for(Paint color:layers)canvas.drawRect(0,0,r.width(),r.height(),color);
        for(Path path:curves)canvas.drawPath(path,filament);
        canvas.restore();
    }
    @Override public void setAlpha(int alpha){wash.setAlpha(alpha);rim.setAlpha(alpha);pool.setAlpha(alpha);filament.setAlpha(alpha);invalidateSelf();}
    @Override public void setColorFilter(ColorFilter filter){wash.setColorFilter(filter);rim.setColorFilter(filter);pool.setColorFilter(filter);filament.setColorFilter(filter);invalidateSelf();}
    @Override public int getOpacity(){return PixelFormat.TRANSLUCENT;}
}
