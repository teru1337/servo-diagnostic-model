"""Small NumPy implementations of randomized classification and isolation forests.

These are new research implementations, not the unavailable original code.
"""
import math
import numpy as np


def _gini(y, classes):
    if not len(y): return 0.0
    p=np.bincount(y,minlength=classes)/len(y)
    return 1.0-float(p@p)


def fit_classifier(x,y,seed=42,trees=30,max_depth=10,min_leaf=3):
    x=np.asarray(x,float); y=np.asarray(y,int); rng=np.random.default_rng(seed)
    assert len(x)==len(y) and len(y)>0 and np.isfinite(x).all()
    classes=int(y.max())+1
    def grow(idx,depth):
        counts=np.bincount(y[idx],minlength=classes); pred=int(np.argmax(counts))
        if depth>=max_depth or len(idx)<2*min_leaf or np.count_nonzero(counts)<2: return {'pred':pred}
        best=None
        cols=rng.choice(x.shape[1],size=max(1,int(math.sqrt(x.shape[1]))),replace=False)
        for col in cols:
            v=x[idx,col]; unique=np.unique(v)
            if len(unique)<2: continue
            possible=(unique[:-1]+unique[1:])/2
            candidates=rng.choice(possible,size=min(10,len(possible)),replace=False)
            for cut in candidates:
                left=v<=cut; n=int(left.sum())
                if n<min_leaf or len(idx)-n<min_leaf: continue
                score=(n*_gini(y[idx[left]],classes)+(len(idx)-n)*_gini(y[idx[~left]],classes))/len(idx)
                if best is None or score<best[0]: best=(score,int(col),float(cut),left)
        if best is None: return {'pred':pred}
        _,col,cut,mask=best
        return {'col':col,'cut':cut,'left':grow(idx[mask],depth+1),'right':grow(idx[~mask],depth+1)}
    forest=[grow(rng.integers(0,len(y),size=len(y)),0) for _ in range(trees)]
    return {'kind':'classifier','trees':forest,'classes':classes}


def predict_classifier(model,x):
    x=np.asarray(x,float); votes=np.zeros((len(x),model['classes']),int)
    for tree in model['trees']:
        for i,row in enumerate(x):
            node=tree
            while 'pred' not in node: node=node['left'] if row[node['col']]<=node['cut'] else node['right']
            votes[i,node['pred']]+=1
    return votes.argmax(axis=1)


def _c(n):
    if n<=1: return 0.0
    if n==2: return 1.0
    return 2*(math.log(n-1)+0.5772156649015329)-2*(n-1)/n


def fit_isolation(x,seed=51,trees=60,sample_size=128):
    x=np.asarray(x,float); rng=np.random.default_rng(seed); n=min(sample_size,len(x)); limit=math.ceil(math.log2(n))
    assert n>=2 and np.isfinite(x).all()
    def grow(idx,depth):
        if depth>=limit or len(idx)<=1: return {'size':len(idx)}
        mins=x[idx].min(axis=0); maxs=x[idx].max(axis=0); available=np.flatnonzero(maxs>mins)
        if not len(available): return {'size':len(idx)}
        col=int(rng.choice(available)); cut=float(rng.uniform(mins[col],maxs[col])); mask=x[idx,col]<cut
        if not mask.any() or mask.all(): return {'size':len(idx)}
        return {'col':col,'cut':cut,'left':grow(idx[mask],depth+1),'right':grow(idx[~mask],depth+1)}
    return {'kind':'isolation','sample_size':n,'trees':[grow(rng.choice(len(x),size=n,replace=False),0) for _ in range(trees)]}


def anomaly_score(model,x):
    scores=[]
    for row in np.asarray(x,float):
        paths=[]
        for tree in model['trees']:
            node=tree; depth=0
            while 'size' not in node:
                node=node['left'] if row[node['col']]<node['cut'] else node['right']; depth+=1
            paths.append(depth+_c(node['size']))
        scores.append(2**(-float(np.mean(paths))/_c(model['sample_size'])))
    return np.array(scores)
