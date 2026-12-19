package org.json;
public final class JSONArray {
 private final java.util.List<Object> values=new java.util.ArrayList<>();
 public JSONArray put(Object value){values.add(value);return this;}
 public String optString(int i){return i>=0&&i<values.size()?String.valueOf(values.get(i)):"";}
 public int length(){return values.size();}
}
