export const soundReviewNames={crying:'疑似哭声',scream:'疑似尖叫声',glass_break:'疑似破碎声',alarm:'疑似警报声'};
export const isSafetyOutputTest=event=>event.simulated&&event.status==='test';
export const isRapidMovementReview=event=>event.kind==='visual_review'&&event.visual_kind==='rapid_movement'&&event.basis==='same_pair_rapid_window';
export function safetyEventTitle(event,{includePerson=true}={}){
 if(isSafetyOutputTest(event))return '播报测试';
 if(isRapidMovementReview(event))return '快速搬动';
 if(event.kind==='visual_review'){
  const labels={prone_posture:'疑似趴卧',possible_fall:'疑似跌落',mouth_nose_covered:'宝宝口鼻疑似被盖住',
   unidentified_item_added:'喂养容器疑似加入不明物品',feeding:'观察到喂养',diaper_change:'观察到更换尿布',
   soothing:'观察到安抚动作',rollover:'观察到自主翻身'};
  return labels[event.visual_kind]||'画面待复核';
 }
 if(event.kind==='sound_review'){
  if(event.sound_kind==='crying'&&event.sound_evidence?.pattern==='sustained_infant_cry')return '疑似持续婴儿哭声';
  return soundReviewNames[event.sound_kind]||'声音待核对';
 }
 if(event.kind==='fall')return includePerson?(event.person_name?event.person_name+' · 疑似跌倒':'有人疑似跌倒'):'疑似跌倒';
 return '待核对提醒';
}
