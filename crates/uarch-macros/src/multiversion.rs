use proc_macro2::{TokenStream, TokenTree};
use quote::{format_ident, quote};
use syn::{
    Attribute, FnArg, GenericParam, Ident, ItemFn, Pat, Path, ReturnType, Token, Type,
    TypeParamBound, WherePredicate, parse_quote,
    visit::{self, Visit},
};

use crate::paths::Options;
use uarch_tiers::TierId;

struct TypeCheck<'a> {
    arch: &'a Ident,
    indirect: usize,
    error: Option<syn::Error>,
    in_generics: bool,
}

impl<'ast> Visit<'ast> for TypeCheck<'_> {
    fn visit_path(&mut self, path: &'ast Path) {
        if path.leading_colon.is_none()
            && path
                .segments
                .first()
                .is_some_and(|segment| segment.ident == *self.arch)
        {
            self.error = Some(syn::Error::new_spanned(
                path,
                if self.in_generics {
                    "arch type cannot occur in generic bounds, defaults or where predicates"
                } else {
                    "arch type cannot occur in other parameters or the return type"
                },
            ));
        }
        visit::visit_path(self, path);
    }

    fn visit_macro(&mut self, mac: &'ast syn::Macro) {
        // Signature macros expand after dispatch generation. Their arguments
        // cannot depend on the type parameter removed from the clones.
        let mut pending = vec![mac.tokens.clone()];
        while let Some(tokens) = pending.pop() {
            for token in tokens {
                match token {
                    TokenTree::Group(group) => pending.push(group.stream()),
                    TokenTree::Ident(id) if id == *self.arch => {
                        self.error = Some(syn::Error::new(
                            id.span(),
                            "arch type cannot occur inside a signature macro",
                        ));
                        return;
                    }
                    _ => {}
                }
            }
        }
    }

    fn visit_type(&mut self, ty: &'ast Type) {
        if matches!(ty, Type::ImplTrait(_)) {
            self.error = Some(syn::Error::new_spanned(
                ty,
                "impl Trait is outside the multiversion signature subset",
            ));
        }
        if !self.in_generics
            && self.indirect == 0
            && let Type::Path(path) = ty
        {
            for segment in &path.path.segments {
                let name = segment.ident.to_string();
                if name.starts_with("__m128")
                    || name.starts_with("__m256")
                    || name.starts_with("__m512")
                    || name == "Simd"
                    || (name.ends_with("_t")
                        && name.contains('x')
                        && ["int", "uint", "float", "poly", "bfloat"]
                            .iter()
                            .any(|prefix| name.starts_with(prefix)))
                {
                    self.error = Some(syn::Error::new_spanned(
                        ty,
                        "by-value SIMD is outside the multiversion signature subset",
                    ));
                }
            }
        }
        let indirect = matches!(ty, Type::Reference(_) | Type::Ptr(_));
        self.indirect += usize::from(indirect);
        visit::visit_type(self, ty);
        self.indirect -= usize::from(indirect);
    }
}

fn forbidden_attribute(attr: &Attribute) -> bool {
    if [
        "target_feature",
        "cfg_attr",
        "hot_inline",
        "inline",
        "no_mangle",
        "export_name",
    ]
    .iter()
    .any(|name| attr.path().is_ident(name))
    {
        return true;
    }
    if attr.path().is_ident("unsafe") {
        let tokens = quote!(#attr).to_string();
        return tokens.contains("no_mangle") || tokens.contains("export_name");
    }
    false
}

fn arch_bound(bound: &TypeParamBound) -> bool {
    matches!(bound, TypeParamBound::Trait(t)
        if t.path.segments.last().is_some_and(|s| s.ident == "Arch"))
}

fn arch_parameter(signature: &syn::Signature) -> syn::Result<Ident> {
    let mut arch = None;
    for parameter in signature.generics.type_params() {
        if !parameter.bounds.iter().any(arch_bound) {
            continue;
        }
        if arch.is_some()
            || parameter.default.is_some()
            || parameter.bounds.len() != 1
            || !matches!(parameter.bounds.first(), Some(TypeParamBound::Trait(t))
                if matches!(t.modifier, syn::TraitBoundModifier::None)
                    && t.lifetimes.is_none()
                    && t.path.segments.last().is_some_and(|s| s.arguments.is_empty()))
        {
            return Err(syn::Error::new_spanned(
                parameter,
                "expected a single type parameter A: Arch",
            ));
        }
        arch = Some(parameter.ident.clone());
    }
    if let Some(clause) = &signature.generics.where_clause {
        for predicate in &clause.predicates {
            if let WherePredicate::Type(ty) = predicate
                && ty.bounds.iter().any(arch_bound)
            {
                return Err(syn::Error::new_spanned(
                    predicate,
                    "bind Arch only on the single architecture parameter",
                ));
            }
        }
    }
    arch.ok_or_else(|| {
        syn::Error::new_spanned(signature, "expected a single type parameter A: Arch")
    })
}

fn validate(item: &ItemFn) -> syn::Result<Ident> {
    let signature = &item.sig;
    if signature.asyncness.is_some()
        || signature.constness.is_some()
        || signature.abi.is_some()
        || signature.variadic.is_some()
    {
        return Err(syn::Error::new_spanned(
            signature,
            "multiversion requires an ordinary non-const, non-async Rust function",
        ));
    }
    for attr in &item.attrs {
        if forbidden_attribute(attr) {
            return Err(syn::Error::new_spanned(
                attr,
                "attribute conflicts with generated multiversion clones",
            ));
        }
    }
    let arch = arch_parameter(signature)?;
    let mut inputs = signature.inputs.iter();
    if let Some(receiver) = signature.receiver() {
        if receiver.colon_token.is_some() || !receiver.attrs.is_empty() {
            return Err(syn::Error::new_spanned(
                receiver,
                "expected self, mut self, &self or &mut self",
            ));
        }
        inputs.next();
    }
    let Some(FnArg::Typed(first)) = inputs.next() else {
        return Err(syn::Error::new_spanned(
            signature,
            "expected arch: A before ordinary arguments",
        ));
    };
    if !first.attrs.is_empty()
        || !matches!(&*first.pat, Pat::Ident(pat) if pat.ident == "arch" && pat.by_ref.is_none() && pat.subpat.is_none())
        || !matches!(&*first.ty, Type::Path(ty) if ty.qself.is_none() && ty.path.is_ident(&arch))
    {
        return Err(syn::Error::new_spanned(
            first,
            "first parameter must be arch: A",
        ));
    }
    let mut check = TypeCheck {
        arch: &arch,
        indirect: 0,
        error: None,
        in_generics: true,
    };
    check.visit_generics(&signature.generics);
    check.in_generics = false;
    for input in inputs {
        let FnArg::Typed(input) = input else {
            return Err(syn::Error::new_spanned(
                input,
                "receiver must precede arch: A",
            ));
        };
        if !input.attrs.is_empty() {
            return Err(syn::Error::new_spanned(
                input,
                "parameter attributes are outside the multiversion signature subset",
            ));
        }
        check.visit_type(&input.ty);
    }
    if let ReturnType::Type(_, ty) = &signature.output {
        check.visit_type(ty);
    }
    if let Some(error) = check.error {
        return Err(error);
    }
    Ok(arch)
}

fn baseline(target: &str, features: &[&str]) -> TokenStream {
    quote!(all(target_arch = #target, #(target_feature = #features),*))
}

pub(crate) fn expand(options: Options, mut item: ItemFn) -> syn::Result<TokenStream> {
    options.validate(Some("prune"), false)?;
    let prune = options.mode.is_some();
    let arch = validate(&item)?;
    let root = &options.root;
    // Rust function generics accept no defaults. Keep the const parameter
    // itself so explicit arguments and inference work on both signatures.
    for param in item.sig.generics.const_params_mut() {
        param.eq_token = None;
        param.default = None;
    }
    let original = item.clone();
    let name = &original.sig.ident;
    let cfg = original
        .attrs
        .iter()
        .filter(|a| a.path().is_ident("cfg"))
        .collect::<Vec<_>>();
    let method = item.sig.receiver().is_some();
    let arch_index = usize::from(method);
    let mut forwarded = Vec::new();
    for (index, input) in item.sig.inputs.iter_mut().enumerate() {
        match input {
            FnArg::Receiver(receiver) if receiver.reference.is_none() => receiver.mutability = None,
            FnArg::Typed(input) if index == arch_index => *input.pat = parse_quote!(arch),
            FnArg::Typed(input) => {
                let id = format_ident!("__uarch_arg_{index}");
                *input.pat = parse_quote!(#id);
                forwarded.push(id);
            }
            FnArg::Receiver(_) => {}
        }
    }
    let generics = original
        .sig
        .generics
        .params
        .iter()
        .filter_map(|param| match param {
            GenericParam::Type(t) if t.ident != arch => Some(&t.ident),
            GenericParam::Const(c) => Some(&c.ident),
            _ => None,
        })
        .collect::<Vec<_>>();
    // Late-bound lifetimes cannot be supplied explicitly. Infer all lifetimes.
    let turbofish = (!generics.is_empty()).then(|| quote!(::<#(#generics),*>));
    let qualifier = method.then(|| quote!(Self::));
    let receiver = method.then(|| quote!(self,));
    let v3 = baseline("x86_64", uarch_tiers::X86_V3_FEATURE_LIST);
    let v4 = baseline("x86_64", uarch_tiers::X86_V4_FEATURE_LIST);
    let neon = baseline("aarch64", uarch_tiers::AARCH64_NEON_FEATURE_LIST);
    let tier = quote!(#root::__private::TierId);
    let mut clones = TokenStream::new();
    let mut arms = TokenStream::new();
    for id in TierId::ALL {
        let target = id.target_arch();
        let features = (!id.features().is_empty()).then_some(id.features());
        let mut clone_cfg = target.map(|target| quote!(#[cfg(target_arch = #target)]));
        let mut promotion = None;
        let variant = match id {
            TierId::Scalar => {
                if prune {
                    clone_cfg = Some(quote!(#[cfg(not(any(#v3, #neon)))]));
                }
                "Scalar"
            }
            TierId::X86V3 | TierId::X86V3SlowPdep => {
                if prune {
                    clone_cfg = Some(quote!(#[cfg(all(target_arch = "x86_64", not(#v4)))]));
                }
                if id == TierId::X86V3 {
                    if prune {
                        promotion = Some((
                            quote!(all(#v3, not(#v4))),
                            quote!(#tier::Scalar | #tier::X86V3),
                        ));
                    }
                    "X86V3"
                } else {
                    "X86V3SlowPdep"
                }
            }
            TierId::X86V4 => {
                if prune {
                    promotion = Some((
                        v4.clone(),
                        quote!(#tier::Scalar | #tier::X86V3 | #tier::X86V3SlowPdep | #tier::X86V4),
                    ));
                }
                "X86V4"
            }
            TierId::Aarch64Neon => {
                if prune {
                    promotion = Some((neon.clone(), quote!(#tier::Scalar | #tier::Aarch64Neon)));
                }
                "Aarch64Neon"
            }
        };
        let variant = Ident::new(variant, name.span());
        let clone_name = format_ident!("__uarch_{name}_{}", id.as_str());
        let concrete: Path = parse_quote!(#root::__private::#variant);
        let mut clone = original.clone();
        clone.vis = syn::Visibility::Inherited;
        clone.attrs = original
            .attrs
            .iter()
            .filter(|a| a.path().is_ident("cfg") || a.path().is_ident("allow"))
            .cloned()
            .collect();
        clone.sig.ident = clone_name.clone();
        clone.sig.unsafety = Some(Token![unsafe](name.span()));
        clone.sig.generics.params = clone
            .sig
            .generics
            .params
            .into_iter()
            .filter(|p| !matches!(p, GenericParam::Type(t) if t.ident == arch))
            .collect();
        if clone.sig.generics.params.is_empty() {
            clone.sig.generics.lt_token = None;
            clone.sig.generics.gt_token = None;
        }
        if let Some(FnArg::Typed(first)) = clone.sig.inputs.iter_mut().nth(arch_index) {
            *first.ty = parse_quote!(#concrete);
        }
        // A local alias also resolves references inside opaque macro bodies,
        // while respecting ordinary lexical type shadowing within the function.
        clone
            .block
            .stmts
            .insert(0, parse_quote!(#[allow(dead_code)] type #arch = #concrete;));
        let feature = features.map(|features| quote!(#[target_feature(enable = #features)]));
        // Apply the same target restriction to the definition and its dispatch arm.
        clones.extend(quote! {
            #clone_cfg
            #feature
            #[inline]
            #[allow(clippy::undocumented_unsafe_blocks, reason = "generated token dispatch preserves the sealed Arch capability proof")]
            #clone
        });
        let call = quote!(#qualifier #clone_name #turbofish);
        // SAFETY: A full compilation baseline authorizes the stronger token.
        // Retagging only applies to tokens of exactly the same tier.
        let ordinary = promotion.map(|(gate, pattern)| {
            arms.extend(quote! {
                #[cfg(#gate)]
                #pattern=>unsafe { #call(#receiver #concrete::new_unchecked(), #(#forwarded),*) },
            });
            quote!(#[cfg(not(#gate))])
        });
        arms.extend(quote! {
            #clone_cfg
            #ordinary
            #tier::#variant => unsafe {
                #call(#receiver #root::__private::retag_unchecked::<#arch, #concrete>(arch), #(#forwarded),*)
            },
        });
        if let Some(target) = target {
            arms.extend(quote! {
                #[cfg(not(target_arch = #target))]
                #root::__private::TierId::#variant => ::core::unreachable!("tier unavailable on this target"),
            });
        }
    }
    *item.block = parse_quote!({
        let _ = arch;
        match <#arch as #root::__private::Arch>::TIER { #arms }
    });
    Ok(quote! {
        #(#cfg)*
        #[inline(always)]
        #[allow(clippy::undocumented_unsafe_blocks, reason = "the sealed token or the compilation baseline proves the target features")]
        #item
        #clones
    })
}
